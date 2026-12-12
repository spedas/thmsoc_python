"""Regression tests for CDF metadata updates and safe file replacement."""

from contextlib import redirect_stdout
from copy import deepcopy
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cdflib import cdfread, cdfwrite
import numpy as np

from thmsoc.cdf_updater import (
    CDF_NUMPY_TYPES,
    cdf_generate,
    cdf_get_struct,
    cdf_updater,
    dict_equals,
    set_cdf_variable,
)


def write_variable(cdf, name, data_type, data=None, *, attrs=None,
                   dimensions=None, record_vary=True, **options):
    """Write a small variable using cdflib's public API."""
    cdf.write_var({
        "Variable": name,
        "Data_Type": data_type,
        "Num_Elements": 8 if data_type in (51, 52) else 1,
        "Rec_Vary": record_vary,
        "Dim_Sizes": dimensions or [],
        "Compress": 0,
        **options,
    }, var_attrs=attrs, var_data=data)


class DictionaryComparisonTests(unittest.TestCase):
    def test_different_list_values_and_order_are_detected_without_sorting(self):
        original = {"values": [3, 1, 2]}
        snapshot = deepcopy(original)
        for other in ([3, 1, 4], [1, 2, 3], [3, 1]):
            with self.subTest(other=other):
                self.assertFalse(dict_equals(original, {"values": other}, "a", "b"))
        self.assertEqual(original, snapshot)

    def test_lists_of_dictionaries_can_contain_arrays(self):
        original = {"nested": [{"values": np.array([1.0, np.nan])}]}
        self.assertTrue(dict_equals(original, deepcopy(original), "a", "b"))
        other = {"nested": [{"values": np.array([2.0, np.nan])}]}
        self.assertFalse(dict_equals(original, other, "a", "b"))

    def test_array_shape_dtype_and_values_must_match(self):
        original = {"values": np.array([1, 2], dtype=np.int32)}
        for array in (np.array([[1, 2]], dtype=np.int32),
                      np.array([1, 2], dtype=np.int64),
                      np.array([1, 3], dtype=np.int32)):
            with self.subTest(array=array):
                self.assertFalse(dict_equals(original, {"values": array}, "a", "b"))

    def test_strings_nan_scalars_and_missing_keys(self):
        value = {"strings": np.array(["H", "Z"]), "nan": np.nan, "empty": None}
        self.assertTrue(dict_equals(value, deepcopy(value), "a", "b"))
        self.assertIs(dict_equals(value, {"strings": "H"}, "a", "b"), False)
        self.assertIs(dict_equals({"a": 1}, {"a": "1"}, "a", "b"), False)

    def test_scalar_numpy_datatype_mismatch_returns_false(self):
        self.assertIs(dict_equals({"a": np.int32(1)}, {"a": np.int64(1)},
                                  "a", "b"), False)

    def test_diagnostics_are_only_printed_when_requested(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertFalse(dict_equals({"a": 1}, {"a": "1"}, "a", "b"))
        self.assertEqual(output.getvalue(), "")
        with redirect_stdout(output):
            self.assertFalse(dict_equals({"a": 1}, {"a": "1"}, "a", "b", True))
        self.assertIn("['a']", output.getvalue())


class CdfUpdaterTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.directory / "sample.cdf"
        with cdfwrite.CDF(self.path, {"Checksum": True}) as cdf:
            cdf.write_globalattrs({
                "Logical_file_id": {0: "sample"},
                "Logical_source": {0: "sample"},
                "TITLE": {0: "Original title"},
                "HISTORY": {0: "First entry", 4: "Fifth entry"},
                "NUMBERS": {3: [[1, 2, 3], "CDF_INT2"]},
            })
            cdf.write_variableattrs({"UNUSED_ATTRIBUTE": None})
            write_variable(cdf, "Epoch", 31, np.array([1.0e12, 2.0e12]))
            write_variable(cdf, "samples", 44,
                           np.array([[1.0, -999.0], [np.nan, 4.0]], dtype=np.float32),
                           dimensions=[2], Pad=np.float32(-123.5), attrs={
                               "FILLVAL": [-999.0, "CDF_FLOAT"],
                               "VALIDMIN": [-1000.0, "CDF_DOUBLE"],
                               "DEPEND_0": "Epoch",
                               "DEPEND_1": "labels",
                               "LABL_PTR_1": "labels",
                               "DEPEND_2": "external_dependency",
                               "BOUNDS": [[1, 2, 3], "CDF_INT2"],
                           })
            write_variable(cdf, "labels", 51, ["H", "Z"],
                           dimensions=[2], record_vary=False)
            write_variable(cdf, "unused_support", 4,
                           np.array([10, 20], dtype=np.int32), record_vary=False,
                           dimensions=[2], attrs={"VAR_TYPE": "support_data"})
            write_variable(cdf, "empty_support", 21, attrs={"DEPEND_0": "Epoch"})

    def update_title(self, path=None):
        cdf_updater(outputcdf_fp=path or self.path,
                    updates={"update_attr": {"global": {"TITLE": "Updated title"}}})

    def assert_no_temporary_files(self):
        self.assertFalse(any(path.is_dir() for path in self.directory.iterdir()))

    def test_metadata_update_preserves_data_types_pads_and_dependencies(self):
        before = cdf_get_struct(self.path)
        self.update_title()
        after = cdf_get_struct(self.path)
        self.assertEqual(after["GlobalAttrs"]["TITLE"], {0: "Updated title"})
        self.assertTrue(dict_equals(before["Variables"], after["Variables"], "before", "after"))
        self.assertEqual(after["Variables"]["samples"]["VarData"].dtype, np.float32)
        self.assertEqual(after["Variables"]["unused_support"]["VarData"].dtype, np.int32)
        self.assertIsNone(after["Variables"]["empty_support"]["VarData"])
        self.assertEqual(after["Variables"]["empty_support"]["VarInfo"]["Last_Rec"], -1)
        self.assertIn({"UNUSED_ATTRIBUTE": "Variable"}, after["CDFInfo"]["Attributes"])
        self.assert_no_temporary_files()

    def test_global_entry_numbers_and_attribute_types_are_preserved(self):
        self.update_title()
        with cdfread.CDF(self.path) as cdf:
            self.assertEqual(cdf.attget("HISTORY", 4).Data, "Fifth entry")
            with self.assertRaises((KeyError, ValueError)):
                cdf.attget("HISTORY", 1)
            self.assertEqual(cdf.attget("NUMBERS", 3).Data_Type, "CDF_INT2")
            np.testing.assert_array_equal(cdf.attget("NUMBERS", 3).Data, [1, 2, 3])
            self.assertEqual(cdf.attget("FILLVAL", "samples").Data_Type, "CDF_FLOAT")
            self.assertEqual(cdf.attget("VALIDMIN", "samples").Data_Type, "CDF_DOUBLE")
            self.assertEqual(cdf.attget("BOUNDS", "samples").Data_Type, "CDF_INT2")

    def test_multidimensional_variables_preserve_row_and_column_major_layout(self):
        for majority in ("row_major", "column_major"):
            for record_vary in (True, False):
                with self.subTest(majority=majority, record_vary=record_vary):
                    path = self.directory / f"{majority}_{record_vary}.cdf"
                    shape = (2, 2, 3) if record_vary else (2, 3)
                    data = np.arange(np.prod(shape), dtype=np.float32).reshape(shape)
                    with cdfwrite.CDF(path, {"Majority": majority}) as cdf:
                        write_variable(cdf, "vectors", 21, data,
                                       dimensions=[2, 3], record_vary=record_vary)
                    before = cdf_get_struct(path)
                    cdf_generate(before)
                    after = cdf_get_struct(path)
                    np.testing.assert_array_equal(after["Variables"]["vectors"]["VarData"],
                                                  before["Variables"]["vectors"]["VarData"])

    def test_compressed_file_and_variable_preserve_values(self):
        path = self.directory / "compressed.cdf"
        with cdfwrite.CDF(path, {"Compressed": 6, "Checksum": True}) as cdf:
            write_variable(cdf, "values", 21, np.zeros(1000, dtype=np.float32), Compress=6)
        before = cdf_get_struct(path)
        self.assertEqual(before["CDFInfo"]["CDF"], path)
        cdf_generate(before)
        self.assertTrue(dict_equals(before["Variables"], cdf_get_struct(path)["Variables"],
                                    "a", "b"))

    def test_sparse_records_preserve_virtual_values_and_sparse_mode(self):
        for mode in ("pad_sparse", "prev_sparse"):
            with self.subTest(mode=mode):
                path = self.directory / f"{mode}.cdf"
                with cdfwrite.CDF(path) as cdf:
                    write_variable(cdf, "sparse", 4,
                                   [[0, 3], np.array([10, 40], dtype=np.int32)],
                                   Sparse=mode, Pad=-999)
                before = cdf_get_struct(path)
                cdf_generate(before)
                after = cdf_get_struct(path)
                np.testing.assert_array_equal(after["Variables"]["sparse"]["VarData"],
                                              before["Variables"]["sparse"]["VarData"])
                self.assertEqual(after["Variables"]["sparse"]["VarInfo"]["Sparse"],
                                 before["Variables"]["sparse"]["VarInfo"]["Sparse"])

    def test_rvariables_and_zvariables_are_both_preserved(self):
        path = self.directory / "mixed.cdf"
        with cdfwrite.CDF(path, {"rDim_sizes": [2]}) as cdf:
            write_variable(cdf, "regular", 2, np.array([[1, 2], [3, 4]], dtype=np.int16),
                           Var_Type="rVariable", Dim_Vary=[True])
            write_variable(cdf, "independent", 4, np.array([5, 6], dtype=np.int32),
                           attrs={"DEPEND_0": "regular"})
        before = cdf_get_struct(path)
        cdf_updater(outputcdf_fp=path, updates={"rename_var": {"regular": "renamed"}})
        after = cdf_get_struct(path)
        self.assertEqual(after["CDFInfo"]["rVariables"], ["renamed"])
        self.assertEqual(after["Variables"]["independent"]["VarAttrs"]["DEPEND_0"], "renamed")
        np.testing.assert_array_equal(after["Variables"]["renamed"]["VarData"],
                                      before["Variables"]["regular"]["VarData"])

    def test_single_record_dimensions_are_preserved(self):
        for dimensions in ([], [1], [1, 2]):
            with self.subTest(dimensions=dimensions):
                path = self.directory / "single.cdf"
                data = np.ones((1, *dimensions), dtype=np.float32)
                with cdfwrite.CDF(path, delete=True) as cdf:
                    write_variable(cdf, "values", 21, data, dimensions=dimensions)
                before = cdf_get_struct(path)
                cdf_generate(before)
                self.assertTrue(dict_equals(before["Variables"],
                                            cdf_get_struct(path)["Variables"], "a", "b"))

    def test_utf8_string_records_are_preserved(self):
        path = self.directory / "utf8.cdf"
        values = ["µT", "café"]
        # CDF string widths count bytes, rather than Unicode characters.
        data = b"".join(value.encode("utf-8").ljust(8, b"\x00") for value in values)
        with cdfwrite.CDF(path) as cdf:
            write_variable(cdf, "units", 51, data, attrs={"UNITS": "µT"})
        cdf_generate(cdf_get_struct(path))
        with cdfread.CDF(path, string_encoding="utf-8") as cdf:
            np.testing.assert_array_equal(cdf.varget("units"), values)
            self.assertEqual(cdf.varattsget("units")["UNITS"], "µT")

    def test_populated_epoch16_data_is_preserved_or_update_is_safely_rejected(self):
        path = self.directory / "epoch16.cdf"
        with cdfwrite.CDF(path) as cdf:
            write_variable(cdf, "time", 32, np.array([1 + 2j, 3 + 4j]))
        original = path.read_bytes()
        before = cdf_get_struct(path)
        try:
            cdf_generate(before)
        except ValueError as error:
            # Some cdflib releases interleave EPOCH16 components twice on write.
            self.assertIn("failed verification", str(error))
            self.assertEqual(path.read_bytes(), original)
        else:
            np.testing.assert_array_equal(cdf_get_struct(path)["Variables"]["time"]["VarData"],
                                          before["Variables"]["time"]["VarData"])
        self.assert_no_temporary_files()

    def test_numeric_and_character_cdf_type_codes_survive_rewriting(self):
        for code, dtype in CDF_NUMPY_TYPES.items():
            with self.subTest(code=code):
                path = self.directory / f"type_{code}.cdf"
                if code in (51, 52):
                    values = np.array(["alpha", "beta"])
                elif code == 32:
                    # Exercise EPOCH16 template metadata without inventing records.
                    values = None
                else:
                    values = np.array([1, 2], dtype=dtype)
                with cdfwrite.CDF(path) as cdf:
                    write_variable(cdf, "values", code, values)
                before = cdf_get_struct(path)
                cdf_generate(before)
                with cdfread.CDF(path) as cdf:
                    self.assertEqual(cdf.varinq("values").Data_Type, code)
                    if values is not None:
                        np.testing.assert_array_equal(cdf.varget("values"), values)

    def test_variable_conversion_preserves_metadata_and_epoch16_complex_data(self):
        variable = {
            "VarInfo": {"Variable": "time", "Data_Type": 32,
                        "Last_Rec": 0, "Pad": np.array([3 + 4j])},
            "VarAttrs": {"FILLVAL": None, "VALIDMIN": np.float32(2)},
            "VarData": [1 + 2j],
        }
        metadata = deepcopy(variable)
        set_cdf_variable(variable)
        self.assertEqual(variable["VarData"].dtype, np.complex128)
        np.testing.assert_array_equal(variable["VarData"], [1 + 2j])
        self.assertTrue(dict_equals(variable["VarInfo"], metadata["VarInfo"], "a", "b"))
        self.assertEqual(variable["VarAttrs"], metadata["VarAttrs"])

    def test_unknown_variable_datatype_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unrecognized CDF datatype"):
            set_cdf_variable({"VarInfo": {"Variable": "bad", "Data_Type": -1},
                              "VarData": [1]})

    def test_skip_cast_does_not_rewrite_metadata(self):
        result = cdf_get_struct(self.path, skip_var_cast=True)
        self.assertEqual(result["Variables"]["samples"]["VarInfo"]["Pad"], [-123.5])
        self.assertIsNone(result["Variables"]["empty_support"]["VarData"])

    def test_read_error_for_populated_variable_is_not_treated_as_empty(self):
        with patch.object(cdfread.CDF, "varget", side_effect=ValueError("read failed")):
            with self.assertRaisesRegex(ValueError, "read failed"):
                cdf_get_struct(self.path)

    def test_original_remains_in_place_until_verification_finishes(self):
        original = self.path.read_bytes()
        structure = cdf_get_struct(self.path)
        real_read = cdf_get_struct

        def inspect_temporary(path):
            self.assertEqual(self.path.read_bytes(), original)
            self.assertNotEqual(path, self.path)
            self.assertEqual(path.parent.parent, self.directory)
            return real_read(path)

        with patch("thmsoc.cdf_updater.cdf_get_struct", side_effect=inspect_temporary):
            cdf_generate(structure, {"update_attr": {"global": {"TITLE": "Changed"}}})
        self.assertNotEqual(self.path.read_bytes(), original)
        self.assert_no_temporary_files()

    def test_write_failure_preserves_original_and_cleans_temporary_files(self):
        original = self.path.read_bytes()
        with patch.object(cdfwrite.CDF, "write_var", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.update_title()
        self.assertEqual(self.path.read_bytes(), original)
        self.assert_no_temporary_files()

    def test_readback_failure_preserves_original(self):
        original = self.path.read_bytes()
        structure = cdf_get_struct(self.path)
        with patch("thmsoc.cdf_updater.cdf_get_struct", side_effect=ValueError("unreadable")):
            with self.assertRaisesRegex(ValueError, "unreadable"):
                cdf_generate(structure)
        self.assertEqual(self.path.read_bytes(), original)
        self.assert_no_temporary_files()

    def test_verification_detects_corruption_and_preserves_original(self):
        for corruption in ("data", "dtype", "pad", "dependency", "missing_variable"):
            with self.subTest(corruption=corruption):
                original = self.path.read_bytes()
                structure = cdf_get_struct(self.path)
                real_read = cdf_get_struct

                def read_corrupted(path):
                    result = real_read(path)
                    variable = result["Variables"]["samples"]
                    if corruption == "data":
                        variable["VarData"][0, 0] = 100
                    elif corruption == "dtype":
                        variable["VarInfo"]["Data_Type"] = 45
                    elif corruption == "pad":
                        variable["VarInfo"]["Pad"][0] = -10
                    elif corruption == "dependency":
                        variable["VarAttrs"].pop("DEPEND_2")
                    else:
                        result["Variables"].pop("unused_support")
                    return result

                with patch("thmsoc.cdf_updater.cdf_get_struct", side_effect=read_corrupted):
                    with self.assertRaisesRegex(ValueError, "failed verification"):
                        cdf_generate(structure)
                self.assertEqual(self.path.read_bytes(), original)
                self.assert_no_temporary_files()

    def test_replacement_failure_preserves_original(self):
        original = self.path.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError("locked")):
            with self.assertRaisesRegex(PermissionError, "locked"):
                self.update_title()
        self.assertEqual(self.path.read_bytes(), original)
        self.assert_no_temporary_files()

    def test_new_file_is_not_created_when_verification_fails(self):
        target = self.directory / "new.cdf"
        with patch("thmsoc.cdf_updater.dict_equals", return_value=False):
            with self.assertRaisesRegex(ValueError, "failed verification"):
                cdf_updater(outputcdf_fp=target, mastercdf_fp=self.path)
        self.assertFalse(target.exists())
        self.assert_no_temporary_files()

    def test_template_creates_new_file_and_does_not_modify_master(self):
        original = self.path.read_bytes()
        target = self.directory / "new.cdf"
        cdf_updater(outputcdf_fp=target, mastercdf_fp=self.path)
        self.assertTrue(target.exists())
        self.assertEqual(self.path.read_bytes(), original)
        self.assert_no_temporary_files()

    def test_inputs_are_not_mutated_and_updates_can_be_reused(self):
        structure = cdf_get_struct(self.path)
        original_structure = deepcopy(structure)
        updates = {"update_attr": {"global": {"TITLE": "Updated"}}}
        original_updates = deepcopy(updates)
        cdf_generate(structure, updates)
        cdf_generate(structure, updates)
        self.assertTrue(dict_equals(structure, original_structure, "a", "b"))
        self.assertEqual(updates, original_updates)

    def test_renaming_variable_updates_references_and_keeps_unused_variables(self):
        cdf_updater(outputcdf_fp=self.path,
                    updates={"rename_var": {"Epoch": "Time", "labels": "components"}})
        structure = cdf_get_struct(self.path)
        attrs = structure["Variables"]["samples"]["VarAttrs"]
        self.assertEqual(attrs["DEPEND_0"], "Time")
        self.assertEqual(attrs["DEPEND_1"], "components")
        self.assertEqual(attrs["LABL_PTR_1"], "components")
        self.assertEqual(attrs["DEPEND_2"], "external_dependency")
        self.assertIn("unused_support", structure["Variables"])

    def test_rename_collision_is_rejected_before_writing(self):
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "overwrite"):
            cdf_updater(outputcdf_fp=self.path, updates={"rename_var": {"Epoch": "samples"}})
        self.assertEqual(self.path.read_bytes(), original)

    def test_add_remove_variables_reconciles_variable_list(self):
        variable = deepcopy(cdf_get_struct(self.path)["Variables"]["unused_support"])
        cdf_updater(outputcdf_fp=self.path,
                    updates={"remove_var": ["labels"], "update_var": {"new_support": variable}})
        result = cdf_get_struct(self.path)
        self.assertNotIn("labels", result["Variables"])
        self.assertIn("new_support", result["CDFInfo"]["zVariables"])
        self.assertEqual(result["Variables"]["samples"]["VarAttrs"]["DEPEND_1"], "labels")

    def test_attribute_renames_preserve_types_and_global_entry_numbers(self):
        cdf_updater(outputcdf_fp=self.path, updates={"rename_attr": {
            "global": {"NUMBERS": "VALUES"}, "samples": {"BOUNDS": "LIMITS"},
        }})
        with cdfread.CDF(self.path) as cdf:
            self.assertEqual(cdf.attget("VALUES", 3).Data_Type, "CDF_INT2")
            self.assertEqual(cdf.attget("LIMITS", "samples").Data_Type, "CDF_INT2")

    def test_new_attributes_and_explicit_datatypes_are_written_correctly(self):
        cdf_updater(outputcdf_fp=self.path, updates={"update_attr": {
            "global": {"YEAR": {0: [2026, "CDF_INT2"]}},
            "samples": {"FILLVAL": [-42.0, "CDF_FLOAT"],
                        "COUNTS": np.int16(3), "COMPONENTS": ["H", "Z"]},
        }})
        with cdfread.CDF(self.path) as cdf:
            self.assertEqual(cdf.attget("YEAR", 0).Data_Type, "CDF_INT2")
            self.assertEqual(cdf.attget("FILLVAL", "samples").Data_Type, "CDF_FLOAT")
            self.assertEqual(cdf.attget("FILLVAL", "samples").Data, -42.0)
            self.assertEqual(cdf.attget("COUNTS", "samples").Data_Type, "CDF_INT2")
            np.testing.assert_array_equal(cdf.attget("COMPONENTS", "samples").Data, ["H", "Z"])

    def test_logical_source_update_renames_variables_and_preserves_their_data(self):
        before = cdf_get_struct(self.path)["Variables"]["samples"]["VarData"]
        cdf_updater(outputcdf_fp=self.path, updates={"update_logicalsource": "updated"})
        result = cdf_get_struct(self.path)
        self.assertEqual(result["GlobalAttrs"]["Logical_source"], {0: "updated"})
        self.assertEqual(result["GlobalAttrs"]["Logical_file_id"], {0: "updated"})
        np.testing.assert_array_equal(result["Variables"]["updateds"]["VarData"], before)

    def test_duplicate_attribute_names_are_rejected_without_changing_original(self):
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "duplicate attribute names"):
            cdf_updater(outputcdf_fp=self.path, updates={"update_attr": {
                "global": {"title": "Duplicate title"},
            }})
        self.assertEqual(self.path.read_bytes(), original)
        self.assert_no_temporary_files()

    def test_appending_global_attribute_preserves_gaps(self):
        cdf_updater(outputcdf_fp=self.path,
                    updates={"append_attr": {"global": {"HISTORY": "Sixth entry"}}})
        self.assertEqual(cdf_get_struct(self.path)["GlobalAttrs"]["HISTORY"], {
            0: "First entry", 4: "Fifth entry", 5: "Sixth entry",
        })

    def test_path_object_can_update_master_in_place(self):
        cdf_updater(mastercdf_fp=self.path)
        self.assertTrue(self.path.exists())

    def test_output_path_list_is_processed(self):
        targets = [self.directory / "one.cdf", self.directory / "two.cdf"]
        cdf_updater(outputcdf_fp=targets, mastercdf_fp=self.path, num_parallel_jobs=2)
        self.assertTrue(all(target.exists() for target in targets))

    def test_file_list_trims_newlines_and_overrides_output_path(self):
        target = self.directory / "new.cdf"
        file_list = self.directory / "files.txt"
        file_list.write_text(f"  {target}  \n\n", encoding="utf-8")
        cdf_updater(outputcdf_fp=self.directory / "ignored.cdf",
                    outputcdflist_fp=file_list, mastercdf_fp=self.path)
        self.assertTrue(target.exists())
        self.assertFalse((self.directory / "ignored.cdf").exists())

    def test_parallel_worker_errors_are_reported(self):
        with patch("thmsoc.cdf_updater.cdf_load_and_generate",
                   side_effect=ValueError("worker failed")):
            with self.assertRaisesRegex(ValueError, "worker failed"):
                cdf_updater(outputcdf_fp=[self.path, self.directory / "other.cdf"],
                            num_parallel_jobs=2)


if __name__ == "__main__":
    unittest.main()
