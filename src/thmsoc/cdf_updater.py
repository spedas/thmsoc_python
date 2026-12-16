"""Read, update, and safely rewrite CDF data and metadata."""

from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
import concurrent.futures

from cdflib import cdfread, cdfwrite
import numpy as np

# CDF aliases share a NumPy dtype but retain their distinct CDF type codes.
CDF_NUMPY_TYPES = {
    1: np.int8, 41: np.int8, 2: np.int16, 4: np.int32,
    8: np.int64, 33: np.int64, 11: np.uint8, 12: np.uint16,
    14: np.uint32, 21: np.float32, 44: np.float32,
    22: np.float64, 45: np.float64, 31: np.float64,
    32: np.complex128, 51: np.str_, 52: np.str_,
}

GLOBAL_ATT_REQ = {x.lower():x for x in [
    'Data_type','Data_version','Descriptor','Instrument_type',
    'Logical_file_id','Logical_source','Logical_source_description',
    'Mission_group','PI_affiliation','PI_name','Source_name',
    'TEXT','Acknowledgement','Discipline','Data_processing_level',
    'DOI','File_naming_convention','Generated_by','Generation_date',
    'HTTP_LINK','LINK_TEXT','LINK_TITLE','MODS','Project',
    'Rules_of_use','spase_DatasetResourceID',
    'Time_resolution','Parents','TITLE']}

VARIABLE_ATT_REQ = {x.lower():x for x in [
    'CATDESC','COORDINATE_SYSTEM',
    'DEPEND_0','DEPEND_1','DEPEND_2','DEPEND_3',
    'DISPLAY_TYPE','FIELDNAM','FILLVAL',
    'FORMAT','FORM_PTR',
    'LABLAXIS','LABL_PTR_1','LABL_PTR_2','LABL_PTR_3',
    'UNITS','UNIT_PTR','VALIDMIN','VALIDMAX',
    'VAR_TYPE','DICT_KEY','SCALETYP','SCAL_PTR',
    'VAR_NOTES','AVG_TYPE','MONOTON',
    'SCALEMIN','SCALEMAX','SI_CONVERSION',
    'TIME_BASE','TIME_SCALE','LEAP_SECONDS_INCLUDED',
    'ABSOLUTE_ERROR','BIN_LOCATION','REFERENCE_POSITION',
    'RELATIVE_ERROR','RESOLUTION']}


def _makecdffilelist(cdf_fp: str | Path | list[str] | list[Path] | list[str | Path] | None = None,
                     cdf_template_fp: str | Path | None = None,
                     cdflist_fp: str | Path | None = None,
                     use_template_as_backup: bool = False):
    """Helper function to handle input arguments"""
    
    if cdflist_fp is not None:
        cdffilelist = [Path(line.strip()) for line in
                       Path(outputcdflist_fp).read_text(encoding="utf-8").splitlines()
                       if line.strip()]
    else:
        if cdf_fp is None:
            if use_template_as_backup and cdf_template_fp is None:
                raise ValueError("Template CDF is required.")
            cdf_fp = cdf_template_fp
        if cdf_fp is None:
            raise ValueError("Either CDF filepath or template CDF filepath must be provided.")
        if isinstance(cdf_fp, (str, Path)):
            cdf_fp = [cdf_fp]
        cdffilelist = [Path(path) for path in cdf_fp]
    if not cdffilelist:
        raise ValueError("Output list has no entries. The output paths were not set properly.")
    return cdffilelist


def cdf_check_istp_attribute_case(cdf_fp):
    cdf_struct = cdf_get_struct(cdf_fp,skip_var_data=True)
    updates = {"rename_attr":dict()}
    for gattname in cdf_struct["GlobalAttrs"].keys():
        if gattname.lower() in GLOBAL_ATT_REQ.keys():
            if gattname != GLOBAL_ATT_REQ[gattname.lower()]:
                # gattname is not ISTP compliant case
                if "global" not in updates["rename_attr"].keys():
                    updates["rename_attr"]["global"] = dict()
                updates["rename_attr"]["global"].update(
                    {gattname:GLOBAL_ATT_REQ[gattname.lower()]})
    for vname in cdf_struct["Variables"].keys():
        for vattname in cdf_struct["Variables"][vname].keys():
            if vattname.lower() in VARIABLE_ATT_REQ.keys():
                if vattname != VARIABLE_ATT_REQ[vattname.lower()]:
                    # vattname is not ISTP compliant case
                    if vname not in updates["rename_attr"].keys():
                        updates["rename_attr"][vname] = dict()
                    updates["rename_attr"][vname].update(
                        {vattname:VARIABLE_ATT_REQ[vattname.lower()]})
    if updates == {"rename_attr":dict()}:
        return dict()
    else:
        return updates


def cdf_check_istp(cdf_fp: str | Path | list[str] | list[Path] | list[str | Path] | None = None,
                   cdflist_fp: str | Path | None = None,
                   num_parallel_jobs: int = 1,
                   display=False):
    """Check that attribute names are ISTP compliant
    
    Returns updates dict containing renames required for compliance.
    """
    cdf_filelist = _makecdffilelist(cdf_fp=cdf_fp,
                                    cdflist_fp=cdflist_fp,
                                    use_template_as_backup=False)
    max_workers=1
    if (len(cdf_filelist) > 1) and (num_parallel_jobs > 1):
        max_workers = num_parallel_jobs
    updates_list = []
    if max_workers==1:
        for cdf_fp_current in cdf_filelist:
            updates_list.append(cdf_check_istp_attribute_case(cdf_fp=cdf_fp_current))
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures_iterable = [executor.submit(
                cdf_check_istp_attribute_case,cdf_fp=cdf_fp_current,) 
                for cdf_fp_current in cdf_filelist]
            for future in concurrent.futures.as_completed(futures_iterable):
                updates_list.append(future.result())     
    updates = dict()
    for update_addition in updates_list:
        if isinstance(update_addition,dict):
            for update_action,update_action_dict in update_addition.items():
                if update_action not in updates.keys():
                    updates[update_action] = dict()
                if isinstance(update_action_dict,dict):
                    for scope,scope_update_action_dict in update_action_dict.items():
                        if scope not in updates[update_action].keys():
                            updates[update_action][scope] = dict()
                        if isinstance(updates[update_action][scope],dict):
                            updates[update_action][scope].update(scope_update_action_dict)
                        else:
                            TypeError("Got wrong type for update dict action scope dict")
                else:
                    raise TypeError("Got wrong type for update dict action value")
        else:
            raise TypeError("Got wrong type for update dict.")
    if display:
        print(updates)
    return updates


def _flexible_eq(value1,value2):
    equal = False
    if isinstance(value1, dict) and isinstance(value2, dict):
        if value1.keys() == value2.keys():
            return all(_flexible_eq(value1[key], value2[key])
                        for key in value1)
    elif isinstance(value1, np.ndarray) and isinstance(value2, np.ndarray):
        if value1.shape == value2.shape and value1.dtype == value2.dtype:
            if value1.dtype.kind == "O":
                return all(_flexible_eq(a, b)
                            for a, b in zip(value1.flat, value2.flat))
            equal = np.array_equal(
                value1, value2, equal_nan=value1.dtype.kind in "fc"
            )
    elif isinstance(value1, (list, tuple)) and type(value1) is type(value2):
        if len(value1) == len(value2):
            return all(_flexible_eq(a, b) for (a, b) in enumerate(zip(value1, value2)))
    elif np.isscalar(value1) and np.isscalar(value2):
        if isinstance(value1, np.generic) and isinstance(value2, np.generic):
            if value1.dtype != value2.dtype:
                return False
        equal = np.array_equal(value1, value2)
        if not equal and all(isinstance(value, (float, complex, np.inexact))
                                for value in (value1, value2)):
            equal = np.array_equal(value1, value2, equal_nan=True)
    elif type(value1) is type(value2):
        equal = value1 == value2
    return bool(equal)


def cdf_get_metadata_variation(cdf_fp: str | Path | list[str] | list[Path] | list[str | Path] | None = None,
                               cdflist_fp: str | Path | None = None,
                               num_parallel_jobs: int = 1,
                               display=False):
    """Check for variations in variable names"""
    cdf_filelist = _makecdffilelist(cdf_fp=cdf_fp,
                                    cdflist_fp=cdflist_fp,
                                    use_template_as_backup=False)
    max_workers=1
    if (len(cdf_filelist) > 1) and (num_parallel_jobs > 1):
        max_workers = num_parallel_jobs

    struct_list = []
    if max_workers==1:
        for cdf_fp_current in cdf_filelist:
                struct_list.append(cdf_get_struct(cdf_fp_current,skip_var_data=True))
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures_iterable = [executor.submit(
                cdf_get_struct,cdf_path=cdf_fp_current,skip_var_data=True) 
                for cdf_fp_current in cdf_filelist]
            for future in concurrent.futures.as_completed(futures_iterable):
                struct_list.append(future.result())     

    variations_struct = {'variable names':dict()}
    for cdf_struct in struct_list:
        scopelist = ['global']
        for vname in cdf_struct["Variables"].keys():
            scopelist.append(vname)
        for scope in scopelist:
            if scope == 'global':
                scope_attr_dict = cdf_struct["GlobalAttrs"]
            else:
                scope_attr_dict = cdf_struct["Variables"][scope]["VarAttrs"]

            names_key = f'{scope} attribute names'
            values_key = f'{scope} attribute values'
            if names_key not in variations_struct.keys():
                variations_struct[names_key] = dict()
            if values_key not in variations_struct.keys():
                variations_struct[values_key] = dict()

            for attr_name, attr_value in scope_attr_dict.items():
                # attribute names:
                if attr_name.lower() not in variations_struct[names_key].keys():
                    variations_struct[names_key][attr_name.lower()] = [attr_name]
                else:
                    attr_name_variations = variations_struct[names_key][attr_name.lower()]
                    if attr_name not in attr_name_variations:
                        attr_name_variations.append(attr_name)
                        variations_struct[names_key][attr_name.lower()] = attr_name_variations
                
                # attribute values:
                date_specific_attr = (scope == 'global' and attr_name.lower() in ['logical_file_id','generation_date'])
                if not date_specific_attr:                    
                    if attr_name.lower() not in variations_struct[values_key].keys():
                        variations_struct[values_key][attr_name.lower()] = [attr_value]
                    else:
                        attr_value_variations = variations_struct[values_key][attr_name.lower()]
                        is_in_attr_value_variations = False
                        for vv in attr_value_variations:
                            if _flexible_eq(attr_value,vv):
                                is_in_attr_value_variations = True
                        if not is_in_attr_value_variations:
                            attr_value_variations.append(attr_value)
                            variations_struct[values_key][attr_name.lower()] = attr_value_variations
            
        # check variable names
        for vname in cdf_struct["Variables"].keys():
            if vname.lower() not in variations_struct['variable names'].keys():
                variations_struct['variable names'][vname.lower()] = [vname]
            else:
                var_name_variations = variations_struct['variable names'][vname.lower()]
                if vname not in var_name_variations:
                    var_name_variations.append(vname)
                    variations_struct['variable names'][vname.lower()] = var_name_variations
        
    variation_cats_to_pop = []
    for variations_cat, variations_cat_dict in variations_struct.items():
        variations_to_pop = []
        for variation_name, variation_list in variations_cat_dict.items():
            if len(variation_list) == 1:
                variations_to_pop.append(variation_name)
        for variation_name in variations_to_pop:
            variations_cat_dict.pop(variation_name,None)
        
        if len(variations_cat_dict.keys()) == 0:
            variation_cats_to_pop.append(variations_cat)
    for variations_cat in variation_cats_to_pop:
        variations_struct.pop(variations_cat,None)

    if display:
        print(variations_struct)
    
    return variations_struct


def set_cdf_variable(cdf_variable: dict) -> dict:
    """Cast variable data to its declared CDF type without changing metadata.

    Pad values and attributes have their own stored types and must remain intact.
    In particular, an empty template variable must not acquire a fill record.
    """
    info = cdf_variable["VarInfo"]
    try:
        dtype = CDF_NUMPY_TYPES[info["Data_Type"]]
    except KeyError as error:
        raise ValueError(
            f"Unrecognized CDF datatype for variable {info['Variable']!r}"
        ) from error
    if cdf_variable["VarData"] is not None:
        cdf_variable["VarData"] = np.asarray(cdf_variable["VarData"], dtype=dtype)
    return cdf_variable


def dict_equals(dict1: dict, dict2: dict, name1: str, name2: str,
                verbose: bool = False) -> bool:
    """Compare nested CDF dictionaries without modifying either input.

    Array shapes and dtypes must match. Lists are ordered, dictionaries are not,
    and corresponding NaNs compare equal. Diagnostics identify the differing key.
    """
    def compare(value1, value2, location):
        equal = False
        if isinstance(value1, dict) and isinstance(value2, dict):
            if value1.keys() == value2.keys():
                return all(compare(value1[key], value2[key], f"{location}[{key!r}]")
                           for key in value1)
        elif isinstance(value1, np.ndarray) and isinstance(value2, np.ndarray):
            if value1.shape == value2.shape and value1.dtype == value2.dtype:
                if value1.dtype.kind == "O":
                    return all(compare(a, b, location)
                               for a, b in zip(value1.flat, value2.flat))
                equal = np.array_equal(
                    value1, value2, equal_nan=value1.dtype.kind in "fc"
                )
        elif isinstance(value1, (list, tuple)) and type(value1) is type(value2):
            if len(value1) == len(value2):
                return all(compare(a, b, f"{location}[{index}]")
                           for index, (a, b) in enumerate(zip(value1, value2)))
        elif np.isscalar(value1) and np.isscalar(value2):
            if isinstance(value1, np.generic) and isinstance(value2, np.generic):
                if value1.dtype != value2.dtype:
                    if verbose:
                        print(f"Datatype mismatch at {location}: "
                              f"{value1.dtype} != {value2.dtype}")
                    return False
            equal = np.array_equal(value1, value2)
            if not equal and all(isinstance(value, (float, complex, np.inexact))
                                 for value in (value1, value2)):
                equal = np.array_equal(value1, value2, equal_nan=True)
        elif type(value1) is type(value2):
            equal = value1 == value2
        if not equal and verbose:
            print(f"Mismatch at {location} between {name1} and {name2}")
        return bool(equal)

    return compare(dict1, dict2, name1)


def dict_number_pair(dict_to_convert: dict) -> dict:
    """Convert global attribute values to entry-number dictionaries in place."""
    for key, value in dict_to_convert.items():
        if not isinstance(value, dict):
            dict_to_convert[key] = dict(enumerate(value)) if isinstance(value, list) else {0: value}
    return dict_to_convert

def cdf_get_struct(cdf_path: str | Path,
                   cdf_path_override: str | Path | None = None,
                   skip_var_cast: bool = False,
                   skip_var_data: bool = False) -> dict:
    """Read every CDF variable, including unused and empty support variables.

    Attribute values remain available in GlobalAttrs and VarAttrs. Their original
    CDF type tokens are stored separately in GlobalAttrTypes and VarAttrTypes so
    cdflib does not infer wider or different types when rewriting them.
    """
    with cdfread.CDF(cdf_path, validate=True, string_encoding="utf-8") as cdf:
        info = asdict(cdf.cdf_info())
        # For compressed files cdflib reports its temporary decompressed path.
        info["CDF"] = Path(cdf_path_override if cdf_path_override is not None else cdf_path)
        metadata = {
            "CDFInfo": info,
            "GlobalAttrs": {},
            "GlobalAttrTypes": {},
            "Variables": {},
        }
        for attribute in info["Attributes"]:
            for name, scope in attribute.items():
                if scope != "Global":
                    continue
                values = metadata["GlobalAttrs"][name] = {}
                types = metadata["GlobalAttrTypes"][name] = {}
                # globalattsget() discards entry numbers when entries have gaps.
                for entry in range(cdf.attinq(name).max_gr_entry + 1):
                    try:
                        value = cdf.attget(name, entry)
                    except (KeyError, ValueError) as error:
                        if error.args != ("The entry does not exist",):
                            raise
                        continue
                    values[entry] = value.Data
                    types[entry] = value.Data_Type

        for name in info["rVariables"] + info["zVariables"]:
            var_info = asdict(cdf.varinq(name))
            attrs = {attr: cdf.attget(attr, name)
                     for attr in cdf.varattsget(name)}
            variable = {
                "VarInfo": var_info,
                "VarAttrs": {attr: value.Data for attr, value in attrs.items()},
                "VarAttrTypes": {attr: value.Data_Type for attr, value in attrs.items()},
                "VarData": None if var_info["Last_Rec"] < 0 or skip_var_data else cdf.varget(name),
            }
            # A read failure for a variable with records must stop the update.
            metadata["Variables"][name] = (
                variable if skip_var_cast else set_cdf_variable(variable)
            )

    if metadata["GlobalAttrs"].get("Logical_file_id") == {0: " "}:
        metadata["GlobalAttrs"]["Logical_file_id"][0] = Path(cdf_path).stem
    return metadata


def cdf_update_struct(cdf_struct:dict,updates:dict) -> dict:
    """
    Update CDF dictionary recursively using update instructions. Returns updated CDF dictionary.
    """
    for update_action in updates.keys():
        update_action_obj=updates[update_action]
        match update_action:
            case "update_logicalsource":
                # queues a bunch of updates and calls cdf_update_struct recursively.
                old_logicalsource=cdf_struct["GlobalAttrs"]["Logical_source"][0]
                new_logicalsource=update_action_obj
                new_changes = {
                    "update_attr":{"global":{}},
                    "rename_var":{}
                }
                new_changes["update_attr"]["global"].update({"Logical_source":new_logicalsource})

                if cdf_struct["GlobalAttrs"]["Logical_file_id"][0] == " ":
                    # should not be reached since cdf_struct load routine generates one if it's blank 
                    raise ValueError("Logical file ID is blank!")
                if old_logicalsource in cdf_struct["GlobalAttrs"]["Logical_file_id"][0]:
                    id_suffix = (cdf_struct["GlobalAttrs"]["Logical_file_id"][0].split(old_logicalsource))[-1]
                    new_changes["update_attr"]["global"].update({"Logical_file_id":new_logicalsource+id_suffix})
                # Remove level from logical source before checking variable names:
                var_format=old_logicalsource
                new_var_format=new_logicalsource
                if "l2_" in old_logicalsource:
                    var_format="".join(old_logicalsource.split("l2_",1))
                if "l2_" in new_logicalsource:
                    new_var_format="".join(new_logicalsource.split("l2_",1))
                for var in cdf_struct["Variables"].keys():
                    # Check if a variable is formatted like the logical source, excluding the level
                    if var_format in var:
                        var_suffix = (var.split(var_format))[-1] # should contain _unit, _labl, _epoch, etc...
                        new_changes["rename_var"].update({var:new_var_format+var_suffix}) # reconstructs the variable using the new logical source excluding the level and tacking the suffix on at the end
                    elif len(var) >= 9:
                        # If variable is a component of the B field, apply additional changes:
                        if var[0:9] in ["thg_magh_","thg_magd_","thg_magz_"]:
                            var_suffix = (var.split(var[0:9]))[-1] # should be station code + time resolution (if present)
                            # Remove "thg_mag_" from the new var format
                            new_var_format_suffix=(new_var_format.split("thg_mag_"))[-1]
                            if var_suffix in new_var_format_suffix:
                                new_changes["rename_var"].update({var:var[0:9]+new_var_format_suffix})
                            else:
                                raise ValueError("Component variable name doesn't match logical source.")
                cdf_struct = cdf_update_struct(cdf_struct,new_changes)
            case "rename_var":
                rename_dict = update_action_obj
                variables = cdf_struct["Variables"]
                for old_name in rename_dict:
                    if old_name not in variables:
                        raise ValueError(f"Variable {old_name!r} does not exist")
                new_names = [rename_dict.get(name, name) for name in variables]
                if len(new_names) != len(set(new_names)):
                    raise ValueError("Renaming would overwrite an existing variable")
                cdf_struct["Variables"] = dict(zip(new_names, variables.values()))
                for key in ("rVariables", "zVariables"):
                    cdf_struct["CDFInfo"][key] = [
                        rename_dict.get(name, name)
                        for name in cdf_struct["CDFInfo"].get(key, [])
                    ]
                cdf_struct = cdf_update_struct(
                    cdf_struct, {"update_var_dependencies": rename_dict}
                )
            case "update_var_dependencies":
                dep_updates_dict = update_action_obj
                new_changes = {
                    "update_attr":{}
                }
                for varname in cdf_struct["Variables"].keys():
                    var_attrs = cdf_struct["Variables"][varname]["VarAttrs"]
                    # check variable attributes for dependencies:
                    var_attrs_str_vals = [v for v in var_attrs.values() if type(v) is str]
                    outdated_dependencies = list(set(dep_updates_dict.keys()) & set(var_attrs_str_vals))
                    if len(outdated_dependencies) > 0:
                        new_changes["update_attr"].update({varname:{}})
                        # variable contains dependency in its attributes    
                        for attr in var_attrs.keys():
                            if type(var_attrs[attr]) is str:
                                new_dep_val = dep_updates_dict.get(var_attrs[attr])
                                if new_dep_val is not None:
                                    new_changes["update_attr"][varname].update({attr:new_dep_val})
                cdf_struct = cdf_update_struct(cdf_struct,new_changes)
            case "rename_attr":
                new_changes = {
                    "update_attr":{},
                    "remove_attr":{}
                    }
                for scope in update_action_obj.keys():
                    new_changes["update_attr"].update({scope:{}})
                    new_changes["remove_attr"].update({scope:[]})
                    for attr_oldname in update_action_obj[scope].keys():
                        match scope:
                            case "global":
                                attr_dict = cdf_struct["GlobalAttrs"].get(attr_oldname)
                                attr_types = cdf_struct.setdefault("GlobalAttrTypes", {})
                            case _:
                                # assume scope is variable
                                attr_dict = cdf_struct["Variables"][scope]["VarAttrs"].get(attr_oldname)
                                attr_types = cdf_struct["Variables"][scope].setdefault("VarAttrTypes", {})
                        if attr_dict is not None:
                            new_name = update_action_obj[scope][attr_oldname]
                            new_changes["update_attr"][scope].update({new_name:attr_dict})
                            if attr_oldname in attr_types:
                                attr_types[new_name] = attr_types[attr_oldname]
                            new_changes["remove_attr"][scope].append(attr_oldname)
                cdf_struct = cdf_update_struct(cdf_struct,new_changes)
            case "append_attr":
                new_changes = {"update_attr": {}}
                for scope in update_action_obj.keys():
                    new_changes["update_attr"][scope] = {}
                    for attr_name in update_action_obj[scope]:
                        match scope:
                            case "global":
                                entries = dict(cdf_struct["GlobalAttrs"].get(attr_name, {}))
                                additions = update_action_obj[scope][attr_name]
                                if not isinstance(additions, list):
                                    additions = [additions]
                                next_entry = max(entries, default=-1) + 1
                                entries.update(enumerate(additions, start=next_entry))
                                new_changes["update_attr"][scope][attr_name] = entries
                                continue
                            case _:
                                attr_val = cdf_struct["Variables"][scope]["VarAttrs"].get(attr_name)
                        if type(attr_val) is not list:
                            attr_val = [attr_val]
                        attr_vals_toappend = update_action_obj[scope].get(attr_name)
                        if type(attr_vals_toappend) is not list:
                            attr_vals_toappend = [attr_vals_toappend]
                        for item_to_append in attr_vals_toappend:
                            attr_val.append(item_to_append)
                        new_changes["update_attr"][scope].update({attr_name:attr_val})
                cdf_struct = cdf_update_struct(cdf_struct,new_changes)
            case "update_var":
                cdf_struct["Variables"].update(update_action_obj)
            case "remove_var":
                for var_to_remove in update_action_obj:
                    cdf_struct["Variables"].pop(var_to_remove)
            case "update_attr":
                for scope in update_action_obj.keys():
                    match scope:
                        case "global":
                            cdf_struct["GlobalAttrs"].update(dict_number_pair(update_action_obj[scope]))
                        case _:
                            cdf_struct["Variables"][scope]["VarAttrs"].update(update_action_obj[scope])
            case "remove_attr":
                for scope in update_action_obj.keys():
                    for attr_name in update_action_obj[scope]:
                        match scope:
                            case "global":
                                cdf_struct["GlobalAttrs"].pop(attr_name)
                            case _:
                                cdf_struct["Variables"][scope]["VarAttrs"].pop(attr_name)
                        if not any(attr_name in var["VarAttrs"]
                                   for var in cdf_struct["Variables"].values()):
                            cdf_struct["CDFInfo"]["Attributes"] = [
                                attr for attr in cdf_struct["CDFInfo"].get("Attributes", [])
                                if attr != {attr_name: "Variable"}
                            ]
            case "update_CDFInfo_VarInfo":
                # Update CDFInfo Attributes:
                att_list_g=[]
                for ga_key in cdf_struct["GlobalAttrs"].keys():
                    # Update CDFInfo Global Attributes:
                    att_list_element = {ga_key:'Global'}
                    if att_list_element not in att_list_g:
                        att_list_g.append(att_list_element)
                # Keep declared variable attributes even when no variable uses them.
                att_list_v = [attr for attr in cdf_struct["CDFInfo"].get("Attributes", [])
                              if "Variable" in attr.values()]
                for v in cdf_struct["Variables"].keys():
                    # for each variable, update the VarInfo Variable attribute to be the current name of the CDF variable:
                    cdf_struct["Variables"][v]["VarInfo"]["Variable"] = v
                    # Update CDFInfo Variable Attributes:
                    for va_key in cdf_struct["Variables"][v]["VarAttrs"].keys():
                        att_list_element = {va_key:'Variable'}
                        if att_list_element not in att_list_v:
                            att_list_v.append(att_list_element)
                cdf_struct["CDFInfo"]["Attributes"] = att_list_g + att_list_v
                # Reconcile both variable lists after additions, removals, or renames.
                for key, kind in (("rVariables", "rVariable"),
                                  ("zVariables", "zVariable")):
                    cdf_struct["CDFInfo"][key] = [
                        name for name, variable in cdf_struct["Variables"].items()
                        if variable["VarInfo"].get("Var_Type", "zVariable") == kind
                    ]
            case _:
                raise ValueError(f"ERROR: Update action {update_action} not recognized.")
    # Do one last check to make sure global attribute values are all indexed dictionaries:
    cdf_struct["GlobalAttrs"] = dict_number_pair(cdf_struct["GlobalAttrs"])
    # return cdf_struct:
    return cdf_struct

def validate_updates_dict(updates:dict):
    """
    Checks the keys and values of the updates dictionary against the requirements for cdf_update_struct.

    The updates dictionary has the following form:
    updates {        
        "rename_var": {
            "var_oldname":"var_newname"
        }
        "update_var":{
            "varname":var_dict
        }
        "rename_attr":{
            "global":{attr_oldname:attr_newname}
            "varname":{attr_oldname:attr_newname}
        }
        "update_attr":{
            "global":global_atts_dict
            "varname":var_atts_dict
        }
        "append_attr":{
            "global":global_atts_dict
            "varname":var_atts_dict
        }
        "remove_attr":{
            "global":global_atts_list
            "varname":var_atts_list
        }
        "update_logicalsource": "new_logicalsource_name"
        "remove_var":["varname1","varname2",...]
    }
    """
    def _checktype(name,value,type_to_enforce):
        if isinstance(value,type_to_enforce):
            return
        else:
            raise ValueError(f"{name} value is supposed to be of type: {type_to_enforce}")
    def _checkelementtype(name,elements,type_to_enforce):
        if all(isinstance(x, type_to_enforce) for x in elements):
            return
        else:
            raise ValueError(f"Every element of {name} is supposed to be of type: {type_to_enforce}")
    for keyname,value in updates.items():
        match keyname:
            case "rename_var" | "update_var_dependencies":
                _checktype(keyname,value,dict)
                _checkelementtype(keyname,value.values(),str)
            case "update_var" | "rename_attr" | "update_attr" | "append_attr":
                _checktype(keyname,value,dict)
                _checkelementtype(keyname,value.values(),dict)
            case "remove_attr":
                _checktype(keyname,value,dict)
                _checkelementtype(keyname,value.values(),list)
            case "update_logicalsource":
                _checktype(keyname,value,str)
            case "remove_var":
                _checktype(keyname,value,list)
                _checkelementtype(keyname,value,str)
            case "update_CDFInfo_VarInfo":
                # type of value does not matter
                continue
            case _:
                raise ValueError(f"Update action not recognized: {keyname}")
    return

def _prepare_attribute(value, data_type=None):
    """Return a normalized value and an explicit CDF attribute type token."""
    if (isinstance(value, (list, tuple)) and len(value) == 2
            and isinstance(value[1], str) and value[1].upper().startswith("CDF_")):
        value, data_type = value[0], value[1].upper()
    if value is None:
        value, data_type = "", "CDF_CHAR"
    array = np.asarray(value)
    if data_type is None:
        numpy_tokens = {
            "i1": "CDF_INT1", "i2": "CDF_INT2", "i4": "CDF_INT4",
            "i8": "CDF_INT8", "u1": "CDF_UINT1", "u2": "CDF_UINT2",
            "u4": "CDF_UINT4", "f4": "CDF_REAL4", "f8": "CDF_REAL8",
            "c16": "CDF_EPOCH16",
        }
        data_type = ("CDF_CHAR" if array.dtype.kind in "US" else
                     numpy_tokens.get(array.dtype.str.lstrip("<>=|")))
    code = getattr(cdfwrite.CDF, data_type, None) if data_type else None
    if code not in CDF_NUMPY_TYPES:
        raise ValueError(f"Unsupported CDF attribute type: {data_type or array.dtype}")
    array = np.asarray(value, dtype=CDF_NUMPY_TYPES[code]).reshape(-1)
    if array.size == 0:
        raise ValueError("Numeric CDF attributes must contain at least one value")
    value = array[0] if array.size == 1 else array
    # Use Python strings; NumPy string scalar widths are not part of CDF metadata.
    if code in (51, 52) and array.size == 1:
        value = str(value)
    return value, data_type

def _attribute_for_write(value, data_type):
    # Lists let cdflib count attribute elements correctly, including numeric vectors.
    if isinstance(value, np.ndarray):
        value = value.tolist()
    return [value, data_type]

def _prepare_cdf_attributes(cdf_struct):
    """Normalize attributes on a private copy before writing and verification."""
    global_types = cdf_struct.setdefault("GlobalAttrTypes", {})
    cdf_struct["GlobalAttrTypes"] = {
        name: {} for name in cdf_struct["GlobalAttrs"]
    }
    for name, entries in cdf_struct["GlobalAttrs"].items():
        for entry, value in entries.items():
            entries[entry], data_type = _prepare_attribute(
                value, global_types.get(name, {}).get(entry)
            )
            cdf_struct["GlobalAttrTypes"][name][entry] = data_type
    for variable in cdf_struct["Variables"].values():
        types = variable.get("VarAttrTypes", {})
        variable["VarAttrTypes"] = {}
        for name, value in variable["VarAttrs"].items():
            # New bounds/fill values normally use the variable's declared type.
            data_type = types.get(name)
            if data_type is None and name in ("FILLVAL", "VALIDMIN", "VALIDMAX"):
                code = variable["VarInfo"]["Data_Type"]
                data_type = variable["VarInfo"].get("Data_Type_Description")
                if data_type is None:
                    data_type = next(token for token, number in vars(cdfwrite.CDF).items()
                                     if token.startswith("CDF_") and number == code)
            value, data_type = _prepare_attribute(value, data_type)
            variable["VarAttrs"][name] = value
            variable["VarAttrTypes"][name] = data_type

def _cdf_verification_view(cdf_struct):
    """Select semantic fields; omit writer-generated version and storage offsets.

    Attribute declaration order and compression block sizes can change during a
    rewrite. Variable order, declared types, dimensions, pads, attributes, and all
    data must still agree exactly.
    """
    info = cdf_struct["CDFInfo"]
    result = {
        "CDFInfo": {key: info[key] for key in (
            "Encoding", "Majority", "Checksum", "Compressed", "rDim_sizes",
            "rVariables", "zVariables",
        ) if key in info},
        "GlobalAttrs": cdf_struct["GlobalAttrs"],
        "GlobalAttrTypes": cdf_struct["GlobalAttrTypes"],
        "Variables": {},
    }
    result["CDFInfo"]["Attributes"] = dict(
        item for attribute in info["Attributes"] for item in attribute.items()
    )
    for name, variable in cdf_struct["Variables"].items():
        result["Variables"][name] = {
            "VarInfo": {key: value for key, value in variable["VarInfo"].items() if key not in "Pad"}, #if key not in ("Num", "Block_Factor") and not (key == "Pad" and value is None)
            "VarAttrs": variable["VarAttrs"],
            "VarAttrTypes": variable["VarAttrTypes"],
            "VarData": variable["VarData"],
        }
    return result

def _variable_data_for_write(variable, majority):
    """Arrange logical data in cdflib's storage order without altering it."""
    info = variable["VarInfo"]
    data = variable["VarData"]
    if data is None:
        return None
    if majority.lower() == "column_major":
        # cdflib reads dimensions into NumPy order but writes flat bytes.
        first_axis = 1 if info["Rec_Vary"] else 0
        axes = list(range(first_axis)) + list(range(data.ndim - 1, first_axis - 1, -1))
        data = data.transpose(axes)
    if info["Data_Type"] in (51, 52):
        # String field widths count bytes; padding Unicode characters can overrun
        # a field and corrupt the following record. Bytes also support any rank.
        width = info["Num_Elements"]
        strings = [str(value).encode("utf-8") for value in data.flat]
        if any(len(value) > width for value in strings):
            raise ValueError(f"String data exceeds the field width for {info['Variable']!r}")
        data = b"".join(value.ljust(width, b"\x00") for value in strings)
    if info.get("Sparse", "no_sparse").lower() != "no_sparse":
        # varget returns virtual as well as physical sparse records.
        data = [list(range(info["Last_Rec"] + 1)), data]
    return data


def cdf_generate(output_cdf_struct: dict, updates: dict | None = None):
    """Write and verify a temporary CDF, then atomically replace the destination.

    The temporary directory is beside the destination so replacement stays on the
    same filesystem. Any write, read, or verification failure leaves the original
    file intact. Caller-owned structures and update instructions are not mutated.
    """
    updates = deepcopy(updates) if updates is not None else {}
    validate_updates_dict(updates)
    # TODO: what is the purpose of this? check unittests?
    updates.pop("update_CDFInfo_VarInfo", None)
    updates["update_CDFInfo_VarInfo"] = None
    expected = cdf_update_struct(deepcopy(output_cdf_struct), updates)
    output_path = Path(expected["CDFInfo"]["CDF"])
    attributes = [next(iter(attr)).lower()
                  for attr in expected["CDFInfo"]["Attributes"]]
    if len(attributes) != len(set(attributes)):
        raise ValueError(f"{output_path.name} has duplicate attribute names")
    for variable in expected["Variables"].values():
        set_cdf_variable(variable)
    _prepare_cdf_attributes(expected)

    with TemporaryDirectory(prefix=f".{output_path.stem}-", dir=output_path.parent) as directory:
        temporary_path = Path(directory) / output_path.with_suffix(".cdf").name
        with cdfwrite.CDF(temporary_path, cdf_spec=expected["CDFInfo"]) as cdf:
            # Declare attributes first, retaining attributes without any entries.
            for attribute in expected["CDFInfo"]["Attributes"]:
                for name, scope in attribute.items():
                    if scope == "Global":
                        cdf.write_globalattrs({name: {
                            entry: _attribute_for_write(
                                value, expected["GlobalAttrTypes"][name][entry]
                            ) for entry, value in expected["GlobalAttrs"][name].items()
                        }})
                    else:
                        cdf.write_variableattrs({name: None})
            for variable in expected["Variables"].values():
                info = deepcopy(variable["VarInfo"])
                if isinstance(info.get("Pad"), str):
                    # cdflib takes the first item of any sequence, including str.
                    info["Pad"] = [info["Pad"]]
                cdf.write_var(
                    var_spec=info,
                    var_attrs={name: _attribute_for_write(
                        value, variable["VarAttrTypes"][name]
                    ) for name, value in variable["VarAttrs"].items()},
                    var_data=_variable_data_for_write(variable, expected["CDFInfo"]["Majority"]),
                )
        print(f"{output_path.name} has been generated! Validating...")
        actual = cdf_get_struct(temporary_path)
        if not dict_equals(_cdf_verification_view(expected),
                           _cdf_verification_view(actual),
                           "expected", "actual", verbose=True):
            raise ValueError(f"Generated {output_path.name} failed verification check")
        temporary_path.replace(output_path)
    print(f"{output_path.name} passed verification check!")


def cdf_load_and_generate(outputcdf_fp: str | Path,
                          mastercdf_fp: str | Path | None = None,
                          updates: dict | None = None,
                          file_creation_forbidden: bool = False):
    """Update an existing file, or create one using the supplied master CDF."""
    output_path = Path(outputcdf_fp)
    if output_path.exists():
        cdf_output = cdf_get_struct(output_path)
    else:
        if file_creation_forbidden:
            raise ValueError(f"Target file {output_path} does not exist and file creation is forbidden; exiting...")
        if mastercdf_fp is None:
            raise ValueError("The output CDF does not exist; provide mastercdf_fp as a template")
        master_path = Path(mastercdf_fp)
        if not master_path.is_file():
            raise ValueError(f"The master CDF does not exist: {master_path}")
        cdf_output = cdf_get_struct(master_path, cdf_path_override=output_path)
    cdf_generate(cdf_output, updates)

def cdf_update_master_and_data(mastercdf_new_fp: str | Path | None = None,
                               mastercdf_prod_fp: str | Path | None = None,
                               outputcdflist_fp: str | Path | None = None,
                               updates: dict | None = None,
                               num_parallel_jobs: int = 1):
    """Queue a mastercdf to be updated/created first, and then update a list of files using the new mastercdf."""
    import datetime as dt
    from datetime import timezone
    time_start = dt.datetime.now(timezone.utc)
    # Update mastercdf first:
    cdf_updater(outputcdf_fp=mastercdf_new_fp,
                mastercdf_fp=mastercdf_prod_fp,
                updates=updates)

    # the script should raise an error if there was an issue updating the mastercdf. Assuming it is good,
    # update all of the files according to the filelist:
    cdf_updater(outputcdflist_fp=outputcdflist_fp,
                updates=updates,
                num_parallel_jobs=num_parallel_jobs,
                file_creation_forbidden=True)
    time_end = dt.datetime.now(timezone.utc)
    time_duration = (time_end-time_start).total_seconds()/3600.0
    print(f"Update Complete. Total elapsed time: {time_duration} hours.")


def cdf_updater(outputcdf_fp: str | Path | list[str] | list[Path] | list[str | Path] | None = None,
                outputcdflist_fp: str | Path | None = None,
                mastercdf_fp: str | Path | None = None,
                updates: dict | None = None,
                num_parallel_jobs: int = 1,
                file_creation_forbidden: bool = False):
    """Safely update one or more CDF files using ordered update instructions.

    Existing output files supply their own data and metadata. Missing output
    files use mastercdf_fp as a template. Each file is replaced only after the
    temporary CDF passes verification; a batch failure does not undo files that
    have already passed verification.

    Parameters
    ----------
    outputcdf_fp : str, Path, or list of paths, optional
        Destination files. If omitted, update mastercdf_fp in place.
    outputcdflist_fp : str or Path, optional
        Text file containing one destination path per line. Overrides
        outputcdf_fp; blank lines are ignored.
    mastercdf_fp : str or Path, optional
        Template for destination files that do not exist yet.
    updates : dict, optional
        Actions in the format described by validate_updates_dict, applied in
        insertion order. None leaves the data and metadata unchanged.
    num_parallel_jobs : int, optional
        Maximum worker threads. Values less than one use one worker.

    """
    
    output_filelist = _makecdffilelist(cdf_fp=outputcdf_fp,
                                       cdf_template_fp=mastercdf_fp,
                                       cdflist_fp=outputcdflist_fp,
                                       use_template_as_backup=True)
    
    max_workers=1
    if (len(output_filelist) > 1) and (num_parallel_jobs > 1):
        max_workers = num_parallel_jobs
    print(f"Updating {len(output_filelist)} CDF(s) in {max_workers} job(s)...")
    if max_workers==1:
        for outputcdf_fp_current in output_filelist:
            cdf_load_and_generate(
                outputcdf_fp=outputcdf_fp_current,
                mastercdf_fp=mastercdf_fp,
                updates=updates,
                file_creation_forbidden=file_creation_forbidden)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures_iterable = [executor.submit(
                cdf_load_and_generate,
                outputcdf_fp=outputcdf_fp_current,
                mastercdf_fp=mastercdf_fp,
                updates=updates,
                file_creation_forbidden=file_creation_forbidden) for outputcdf_fp_current in output_filelist]
            for future in concurrent.futures.as_completed(futures_iterable):
                future.result()
    print("Done!")
    return

if __name__ == "__main__":
    import os
    outputcdflist_fp = Path("C:/Users/DC/Documents/Projects/thmsoc_python_tasks/task_49/metadata_update_20261214_files.txt")
    outputcdflist_fp.unlink(missing_ok=True)
    
    datacdf_dir = "C:/Users/DC/Documents/Projects/thmsoc_python_tasks/task_49/lrv_1min/2025"
    datacdf_fp = os.listdir(datacdf_dir)
    
    with open(outputcdflist_fp, 'w') as f:
        for fp in datacdf_fp:
            f.write(f"{datacdf_dir}/{fp}\n")

    mastercdf_dir = Path("C:/Users/DC/Documents/Projects/thmsoc_svn/src/mastercdfs/thg")
    mastercdf_prod_fp = mastercdf_dir / "thg_l2_mag_lrv_00000000_v01.cdf"
    mastercdf_new_fp = mastercdf_dir / "thg_l2_mag_lrv_1min_00000000_v01.cdf"

    updates = cdf_check_istp(cdflist_fp=outputcdflist_fp,num_parallel_jobs=40,display=True)

    variations_dict = cdf_get_metadata_variation(cdflist_fp=outputcdflist_fp,num_parallel_jobs=40,display=True)

    # updates={
    #     "update_logicalsource":"thg_l2_mag_lrv_1min",
    #     "rename_attr":{
    #         "global":{
    #             'Spase_datasetresourceid':'spase_DatasetResourceID'
    #         }
    #     },
    #     "update_attr":{
    #         "global":{
    #             'Time_resolution':'1 minute',
    #             'Generation_date':'20260827',
    #             'spase_DatasetResourceID':' ',
    #             'Logical_source_description':'Higher latitude chain (Lat 64.2, Long 338.3), Ground-based Vector Magnetic Field at Leirvogur, Iceland, 1 minute resolution data.',
    #             'MODS':'Rev-2026-08-27 (dcarpenter): CDF template created.',
    #             'TEXT':'Ground based observatory, affiliated with Science Institute, University of Iceland. Data is preliminary 1 minute resolution data.'
    #             },
    #         "thg_mag_lrv_1min_compno":{
    #             'CATDESC':'Array containing index of H (North), E (East), and Z (vertically down) magnetic field components.',
    #             'FIELDNAM':'HEZ Component Number'
    #             },
    #         "thg_mag_lrv_1min_time":{
    #             'CATDESC':'UTC time, measured in seconds, since 01-Jan-1970 00:00:00',
    #             'FIELDNAM':'Time'
    #             }
    #         }
    #     }
    
    # cdf_update_master_and_data(mastercdf_new_fp=mastercdf_new_fp,
    #                            mastercdf_prod_fp=mastercdf_prod_fp,
    #                            outputcdflist_fp=outputcdflist_fp,
    #                            updates=updates,
    #                            num_parallel_jobs=40)


    
    # # Remove old mastercdf if it exists:
    # mastercdf_dir = "C:/Users/DC/Documents/Projects/thmsoc_svn/src/mastercdfs/thg"
    # path_lrv_old = f"{mastercdf_dir}/thg_l2_mag_lrv_00000000_v01.cdf"
    # path_lrv_new = f"{mastercdf_dir}/thg_l2_mag_lrv_1min_00000000_v01.cdf"
    # path_snkq_old = f"{mastercdf_dir}/thg_l2_mag_snkq_00000000_v01.cdf"
    # path_snkq_new = f"{mastercdf_dir}/thg_l2_mag_snkq_1min_00000000_v01.cdf"



    # Path(path_lrv_new).unlink(missing_ok=True)
    # # Re-create it using cdf_updater:
    # cdf_updater(
    #     mastercdf_fp=path_lrv_old, 
    #     outputcdf_fp=path_lrv_new, 
    #     updates={
    #         "update_logicalsource":"thg_l2_mag_lrv_1min",
    #         "update_attr":{
    #             "global":{
    #                 'Time_resolution':'1 minute',
    #                 'Generation_date':'20260827',
    #                 'spase_DatasetResourceID':' ',
    #                 'Logical_source_description':'Higher latitude chain (Lat 64.2, Long 338.3), Ground-based Vector Magnetic Field at Leirvogur, Iceland, 1 minute resolution data.',
    #                 'MODS':'Rev-2026-08-27 (dcarpenter): CDF template created.',
    #                 'TEXT':'Ground based observatory, affiliated with Science Institute, University of Iceland. Data is preliminary 1 minute resolution data.'   
    #             },
    #             "thg_mag_lrv_1min_compno":{
    #                 'CATDESC':'Array containing index of H (North), E (East), and Z (vertically down) magnetic field components.',
    #                 'FIELDNAM':'HEZ Component Number'
    #             },
    #             "thg_mag_lrv_1min_time":{
    #                 'CATDESC':'UTC time, measured in seconds, since 01-Jan-1970 00:00:00',
    #                 'FIELDNAM':'Time'
    #             }
    #         }
    #     })
    # # Do the same for SNKQ
    # Path(path_snkq_new).unlink(missing_ok=True)
    # cdf_updater(
    #     mastercdf_fp=path_snkq_old, 
    #     outputcdf_fp=path_snkq_new,
    #     updates={
    #         "update_logicalsource":"thg_l2_mag_snkq_1min",
    #         "update_attr":{
    #             "global":{
    #                 'Time_resolution':'1 minute',
    #                 'Generation_date':'20260827',
    #                 'spase_DatasetResourceID':' ',
    #                 'Logical_source_description':'Higher latitude chain (Lat 56.5, Long 280.8), Ground-based Vector Magnetic Field at Sanikiluaq, Canada, 1 minute, CARISMA network',
    #                 'MODS':'Rev-2026-08-27 (dcarpenter): CDF template created.',
    #                 'TEXT':'THEMIS Ground Based Observatory part of the THEMIS GBO effort. Retrieved via NRCAN FDSN web service. Data transmitted via GOES Primary.'
    #             },
    #             'thg_magh_snkq_1min':{
    #                 'DISPLAY_TYPE':'time_series>y=thg_magh_snkq_1min(0)',
    #             },
    #             'thg_magd_snkq_1min':{
    #                 'DISPLAY_TYPE':'time_series>y=thg_magd_snkq_1min(0)',
    #             },
    #             'thg_magz_snkq_1min':{
    #                 'DISPLAY_TYPE':'time_series>y=thg_magz_snkq_1min(0)',
    #             }
    #         }
    #     })
    # print("Loading new LRV structure:")
    # lrv_struct = cdf_get_struct(cdf_path=Path(path_lrv_new))
    # print("Loading new SNKQ structure:")
    # snkq_struct = cdf_get_struct(cdf_path=Path(path_snkq_new))
    print("Main method done!")