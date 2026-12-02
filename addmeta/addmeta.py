#!/usr/bin/env python

from __future__ import print_function

import copy
import csv
import io
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from warnings import warn

import netCDF4 as nc
import yaml
from jinja2 import StrictUndefined, Template, UndefinedError
from jinja2.exceptions import TemplateAssertionError, TemplateRuntimeError


# From https://gist.github.com/angstwad/bf22d1822c38a92ec0a9
def dict_merge(dct, merge_dct):
    """ Recursive dict merge. Inspired by :meth:``dict.update()``, instead of
    updating only top-level keys, dict_merge recurses down into dicts nested
    to an arbitrary depth, updating keys. The ``merge_dct`` is merged into
    ``dct``.
    :param dct: dict onto which the merge is executed
    :param merge_dct: dct merged into dct
    :return: None
    """
    for k, v in merge_dct.items():
        if isinstance(dct.get(k), dict) and isinstance(v, Mapping):
            dict_merge(dct[k], v)
        else:
            dct[k] = v

def read_yaml(fname):
    """Open metadata yaml file and return a dict."""

    yamldict = {}
    with open(fname, 'r') as yaml_file:
        yamldict = yaml.safe_load(yaml_file)

    return yamldict 

def read_metadata(fname):

    metadict = read_yaml(fname)

    # Check if this appears to be a plain key/value yaml file rather
    # than a structured file with 'global' and 'variables' keywords
    assume_global = True
    for key in ["variables", "global", "rename"]:
        if key in metadict and isinstance(metadict[key], dict):
            assume_global = False
            
    if assume_global:
        metadict = {"global": metadict}

    return metadict

def combine_meta(fnames):
    """Read multiple yaml files containing meta data and combine their
    dictionaries. The order of the files is the reverse order of preference, so
    files listed later overwrite fields from files list earlier"""

    allmeta = {}

    for fname in fnames:
        meta = read_metadata(fname)
        dict_merge(allmeta, meta)

    return allmeta

def get_file_metadata(filename):
    """Get file metadata and return as a dict"""

    ncpath = Path(filename)
    ncpath_stat = ncpath.stat()

    metadata = {key: getattr(ncpath_stat, 'st_'+key) for key in ["mtime", "size"]}

    # mtime should be a posix timestamp and thus in UTC
    metadata['mtime'] = isoformat(datetime.fromtimestamp(metadata['mtime'], tz=timezone.utc))

    # Pre-populate from pathlib API
    metadata['parent'] = ncpath.absolute().parent
    metadata['name'] = ncpath.name
    metadata['fullpath'] = str(ncpath.absolute())

    return metadata


def update_history_attr(group, history, verbose=False):
    """
    Update the history attribute with info on this invocation of addmeta.
    Create the history attribute if it doesn't exist yet.
    """
    if verbose: print(f"      + history: {history}")

    # Grab the previous history if it exists
    if "history" in group.ncattrs():
        history = "\n".join([group.getncattr("history"), history])

    # Update the attribute
    group.setncattr("history", history)


CF_REFERENCE_ATTRIBUTES = {
    "ancillary_variables",
    "bounds",
    "cell_measures",
    "climatology",
    "coordinate_interpolation",
    "coordinates",
    "formula_terms",
    "geometry",
    "grid_mapping",
    "location_index_set",
    "mesh",
    "quantization",
    "tie_point_mapping",
}


def _referenced_variables(attribute, value):
    """Return variable names referenced by a CF attribute value."""

    # Reference attributes should be strings, but if not return an empty list
    if not isinstance(value, str):
        return []

    match attribute:
        case "ancillary_variables" | "bounds" | "coordinates":
            # These attributes are space-separated lists of variable names
            return value.split()
        case "cell_measures" | "formula_terms" | "tie_point_mapping":
            # These attributes are in the format attribute:variable pairs
            return [term.strip() for term in re.findall(r":\s*([^\s]+)", value)]
        case "coordinate_interpolation":
            # These attributes are in the format variable: interpolation_variable pairs, 
            # but there can be multiple variables for a single interpolation method
            return value.replace(":", " ").split()
        case _:
            # For any other attribute, return the first word (if any)
            return value.split()[:1]



def _external_variables(rootgrp, metadict):
    """Return external variable names already present or being added."""
    external = rootgrp.__dict__.get("external_variables", "")
    pending = metadict.get("global", {}).get("external_variables", "")
    values = [external, pending]
    return {name for value in values if isinstance(value, str) for name in value.split()}


def _check_cf_references(group, attribute, value, external_variables):
    """Return whether a CF attribute references only known variables."""
    references = _referenced_variables(attribute, value)
    known_variables = set(group.variables) | external_variables

    missing = [reference for reference in references if reference not in known_variables]
    if missing:
        warn(
            f"Skip setting attribute '{attribute}': referenced variable(s) "
            f"{', '.join(missing)} do not exist in the file or external_variables"
        )
        return False

    return True


def add_meta(ncfile, metadict, template_vars, sort_attrs=False, history=None,
             verbose=False, cf_check_var_refs=False):
    """
    Add meta data from a dictionary to a netCDF file
    """
    # There are some operations below that can modify metadict, e.g. while sorting
    # Make a copy to prevent modifications affecting the original object
    metadict = copy.deepcopy(metadict)

    rootgrp = nc.Dataset(ncfile, "r+")
    external_variables = _external_variables(rootgrp, metadict) if cf_check_var_refs else set()

    # Rename variables and dimensions
    if "rename" in metadict:
        rename_dict = metadict["rename"]
        if "variables" in rename_dict:
            for old_name, new_name in rename_dict["variables"].items():
                rename_var_or_dim(rootgrp, old_name, new_name, is_var=True, verbose=verbose)

        if "dimensions" in rename_dict:
            for old_name, new_name in rename_dict["dimensions"].items():
                rename_var_or_dim(rootgrp, old_name, new_name, is_var=False, verbose=verbose)
    
    # Add metadata to matching variables
    if "variables" in metadict:
        for var, attr_dict in metadict["variables"].items():
            if var in rootgrp.variables:
                if sort_attrs:
                    attr_dict = remove_update_sort_attrs(rootgrp.variables[var],
                                                         attr_dict)

                for attr, value in attr_dict.items():
                    set_attribute(rootgrp.variables[var], attr, value, template_vars,
                                  verbose=verbose, var=var,
                                  cf_check_var_refs=cf_check_var_refs,
                                  external_variables=external_variables)

    # Update (or create) the history attribute
    if history:
        update_history_attr(rootgrp, history, verbose=verbose)

    # Set global meta data
    if "global" in metadict:
        if sort_attrs:
            metadict['global'] = remove_update_sort_attrs(rootgrp, metadict['global'])

        for attr, value in metadict['global'].items():
            set_attribute(rootgrp, attr, value, template_vars, verbose=verbose)

    rootgrp.close()

def match_filename_regex(filename, regexs, verbose=False):
    """
    Match a series of regexs against the filename and return a dict
    of jinja template variables
    """
    vars = {}

    for regex in regexs:
        match = re.search(regex, filename)
        if match:
            vars.update(match.groupdict())
    if verbose: print(f'    Matched following filename variables: {vars}')

    return vars

def array_to_csv(array):
    """
    Turn any list, tuple or set into a CSV string and return
    """
    with io.StringIO() as f:
        try:
            writer = csv.writer(f, doublequote=False, quoting=csv.QUOTE_MINIMAL, lineterminator='')
            writer.writerow(array)
        except csv.Error as e:
            # In case of failure return original unmodified
            warn(f"Serialisation failed for '{array}': {e}")
            return array
        else:
            return f.getvalue()

def rename_var_or_dim(group, old_name, new_name, is_var=True, verbose=False):
    """
    Rename a variable or dimensions in group from old_name to new_name.
    Will try to rename a variable if is_var=True, otherwise will try to rename a
    dimension
    """
    s = "variable" if is_var else "dimension"
    try:
        if is_var:
            group.renameVariable(old_name, new_name)
        else:
            group.renameDimension(old_name, new_name)

        if verbose: print(f"      ~ renamed {s} \"{old_name}\" to \"{new_name}\".")
    except KeyError:
        if verbose: print(f"      ~ {s} \"{old_name}\" not found, can't rename to \"{new_name}\"")

def set_attribute(group, attribute, value, template_vars, verbose=False, var=None,
                  cf_check_var_refs=False, external_variables=None):
    """
    Small wrapper to select, delete, or set attribute depending 
    on value passed and expand jinja template variables
    """
    attr_name = f"{var}:{attribute}" if var else attribute

    if value is None:
        if attribute in group.__dict__:
            try:
                group.delncattr(attribute)
            except UndefinedError as e:
                warn(f"Could not delete attribute '{attr_name}': {e}")
                return
            finally:
                if verbose: print(f"      - {attr_name}")
        else:
            if verbose: print(f"      - {attr_name} (nothing to delete)")
    else:
        if isinstance(value, (list, tuple)):
            value = array_to_csv(value)

        # Only valid to use jinja templates on strings
        if isinstance(value, str):
            try:
                value, convert_to_number = detect_number_filter(value)

                value = Template(value, undefined=StrictUndefined).render(template_vars)

                if convert_to_number:
                    # Try to convert to an integer first then a float
                    try:
                        value = int(value)
                    except ValueError:
                        value = float(value)
                if (cf_check_var_refs and isinstance(group, nc.Variable)
                    and attribute in CF_REFERENCE_ATTRIBUTES):
                    if not _check_cf_references(
                            group.group(), attribute, value, external_variables or set()):
                        # If any variables referenced by the attribute are missing skip it
                        return
            except UndefinedError as e:
                warn(f"Skip setting attribute '{attr_name}': {e}")
                return
            except (TemplateRuntimeError, TemplateAssertionError) as e:
                # '| remove' is not a valid jinja filter so one of these errors
                # will be raised
                if "No filter named 'remove'" in e.message:
                    # Call this function again but with None as the value in
                    # order to remove the attribute
                    if verbose: f"Remove filter found, removing {attribute}"
                    set_attribute(group, attribute, None, template_vars,
                                  verbose=verbose, var=var,
                                  cf_check_var_refs=cf_check_var_refs,
                                  external_variables=external_variables)

                    # We don't want to print in the finally in this case
                    verbose = False

                    return
                else:
                    raise
            finally:
                if verbose: print(f"      + {attr_name}: {value}")

        group.setncattr(attribute, value)

def detect_number_filter(value):
    """
    Look for the jinja-like filter "| number".
    
    If found return the value string with "| number" removed and True
    Otherwise return the value string and False

    - There might be multiple occurances of "| number"
    - Number of whitespace characters is unknown
    """
    # Match "| number }}" with any number of whitespace between
    regx = re.compile(r"(\|\s*number)\s*}}")
    matches = re.findall(regx, value)
    if matches:
        # Remove the "| number" with however many spaces as captured by the regex
        # Do this in a loop just in case there were multiple permutations of '| number'
        for match in matches:
            value = value.replace(match, '')

        return value, True
    else:
        return value, False

def serialise_dict_values(dictionary):
    """Serialise any list or arrays values in a dictionary"""
    return {k: array_to_csv(v) if isinstance(v, (tuple, list)) else v for k, v in dictionary.items()}

def load_data_files(datafiles):
    """Load key/data from json files, and return a namespaced dict"""

    namespace_dict = {}

    for datafile in [Path(f) for f in datafiles]: 
        namespace_dict[datafile.stem] = serialise_dict_values(read_yaml(datafile))

    return namespace_dict

def find_and_add_meta(ncfiles, metadata, kwdata, fnregexs, sort_attrs=False, history=None,
                      verbose=False, cf_check_var_refs=False):
    """
    Add meta data from 1 or more yaml formatted files to one or more
    netCDF files
    """

    template_vars = copy.deepcopy(kwdata)

    if verbose: print("Processing netCDF files:")
    for fname in ncfiles:
        if verbose: print(f"  {fname}")

        # Match supplied regex against filename and add metadata
        template_vars['__file__'] = match_filename_regex(fname, fnregexs, verbose)

        # Add file metadata
        template_vars['__file__'].update(get_file_metadata(fname))

        # Add special __datetime__.now template variable
        template_vars['__datetime__'] = {'now':  isoformat(datetime.now(timezone.utc)) }

        add_meta(
            fname,
            metadata,
            template_vars,
            sort_attrs=sort_attrs,
            history=history,
            verbose=verbose,
            cf_check_var_refs=cf_check_var_refs,
        )

def skip_comments(file):
    """Skip lines that begin with a comment character (#) or are empty
    """
    for line in file:
        sline = line.strip()
        if not sline.startswith('#') and not sline == '':
            yield sline
    
def list_from_file(fname):
    with open(fname, 'rt') as f:
        filelist = [Path(fname).parent / file for file in skip_comments(f)]

    return filelist

def remove_update_sort_attrs(ncgroup, attr_dict):
    """
    Remove the attributes from a netCDF group, merge the removed attrs with the
    provided dictionary (favouring the dict) and return the sorted result.
    """
    # | merges two dicts preferring keys from the right
    return order_dict(delete_group_attributes(ncgroup) | attr_dict)

def delete_group_attributes(ncgroup):
    """
    Delete all attributes for a netCDF group and return as dict
    """
    deleted = {}

    for attr in ncgroup.ncattrs():
        # Not allow to add _FillValue as attr after variable creation
        # Thus can't add it back on while sorting
        if not (isinstance(ncgroup, nc.Variable) and attr == "_FillValue"):
            deleted[attr] = ncgroup.getncattr(attr)
            ncgroup.delncattr(attr)
    
    return deleted

def order_dict(unsorted):
    """
    Return dict sorted by key, case-insensitive
    """
    return dict(sorted(unsorted.items(), key=lambda item: item[0].casefold()))

def isoformat(dt):
    """
    Return a string representing the datetime using ISO8601 with second precision
    and with 'Z' instead of '+00:00' for UTC/Zulu time.

    If timezone is not present or not '+00:00' then do nothing to the timezone.
    """
    return dt.isoformat(timespec='seconds').replace('+00:00', 'Z')
