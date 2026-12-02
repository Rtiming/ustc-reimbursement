import unittest
import tempfile
import os
from pathlib import Path
from unittest.mock import patch
from assistant_api import atomic_json, read_json

class AtomicJsonTests(unittest.TestCase):
    @unittest.skipUnless(os.name=="nt","Windows??????")
    def test_transient_replace_retries_only_the_publish_and_permanent_failure_keeps_old_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"state.json";atomic_json(path,{"value":"old"})
            real=os.replace
            error=PermissionError("synthetic sharing violation");error.winerror=32
            calls=[]
            def transient(source,target):
                calls.append((source,target))
                if len(calls)==1:raise error
                return real(source,target)
            with patch("assistant_api.os.replace",side_effect=transient),patch("assistant_api.time.sleep"):
                atomic_json(path,{"value":"new"})
            self.assertEqual(len(calls),2);self.assertEqual(read_json(path),{"value":"new"})
            with patch("assistant_api.os.replace",side_effect=error),patch("assistant_api.time.sleep"):
                with self.assertRaises(PermissionError):atomic_json(path,{"value":"never published"})
            self.assertEqual(read_json(path),{"value":"new"})

    def test_windows_read_json_retries_transient_permission_error_and_stops_on_permanent(self):
        import errno
        import assistant_files

        def make_winerror(code):
            err = PermissionError("sharing violation")
            err.winerror = code
            return err

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "running.json"
            atomic_json(path, {"worker_pid": 1234})
            real_read_text = Path.read_text
            for make_err in (
                lambda: PermissionError(errno.EACCES, "Permission denied", str(path)),
                lambda: make_winerror(5),
                lambda: make_winerror(32),
                lambda: make_winerror(33),
            ):
                calls = []
                def flaky(self_path, *args, _make=make_err, **kwargs):
                    calls.append(self_path)
                    if len(calls) == 1:
                        raise _make()
                    return real_read_text(self_path, *args, **kwargs)
                with patch.object(assistant_files, "_is_windows", return_value=True), patch.object(Path, "read_text", flaky), patch("assistant_files.time.sleep"):
                    self.assertEqual(assistant_files.read_json(path), {"worker_pid": 1234})
                self.assertEqual(len(calls), 2)
            # Non-transient winerror fails immediately without retrying.
            other_calls = []
            def non_transient(self_path, *args, **kwargs):
                other_calls.append(self_path)
                raise make_winerror(19)
            with patch.object(assistant_files, "_is_windows", return_value=True), patch.object(Path, "read_text", non_transient), patch("assistant_files.time.sleep"):
                with self.assertRaises(PermissionError):
                    assistant_files.read_json(path)
            self.assertEqual(len(other_calls), 1)
            # Permanent PermissionError still fails after bounded retries on Windows.
            perm_calls = []
            def always_fail(self_path, *args, **kwargs):
                perm_calls.append(self_path)
                raise PermissionError(errno.EACCES, "Permission denied", str(self_path))
            with patch.object(assistant_files, "_is_windows", return_value=True), patch.object(Path, "read_text", always_fail), patch("assistant_files.time.sleep"):
                with self.assertRaises(PermissionError):
                    assistant_files.read_json(path)
            self.assertEqual(len(perm_calls), 8)
            # Non-Windows never retries PermissionError.
            posix_calls = []
            def posix_fail(self_path, *args, **kwargs):
                posix_calls.append(self_path)
                raise PermissionError(errno.EACCES, "Permission denied", str(self_path))
            with patch.object(assistant_files, "_is_windows", return_value=False), patch.object(Path, "read_text", posix_fail), patch("assistant_files.time.sleep"):
                with self.assertRaises(PermissionError):
                    assistant_files.read_json(path)
            self.assertEqual(len(posix_calls), 1)

    def test_result_rereads_status_when_pidfile_vanishes_mid_poll(self):
        import assistant_api

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            service = assistant_api.AssistantService(root)
            service.new_case("demo_case")
            job_id = "j_" + "a" * 24
            folder = service.jobs / "demo_case" / job_id
            folder.mkdir(parents=True)
            atomic_json(folder / "status.json", {"status": "running", "operation": "material_intake"})
            atomic_json(folder / "running.json", {"worker_pid": 999999})
            real_read_json = assistant_api.read_json
            seen = []

            def racing_read_json(path):
                p = Path(path)
                if p.parent == folder:
                    seen.append(p.name)
                if p.name == "running.json":
                    atomic_json(folder / "status.json", {"status": "completed", "exit_code": 0, "operation": "material_intake"})
                    p.unlink(missing_ok=True)
                    raise FileNotFoundError(str(p))
                return real_read_json(p)

            with patch.object(assistant_api, "read_json", side_effect=racing_read_json):
                result = service.result("demo_case", job_id)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(seen, ["status.json", "running.json", "status.json"])
