"""Optional dependency refusals: no real Windows process or database."""
import builtins
import ctypes
import os
import unittest
from unittest.mock import Mock, patch

from unified_system import windows_job
from unified_system.donor_retirement import pg_source


def deny(root):
    real = builtins.__import__
    def guarded(name, *args, **kwargs):
        if name == root or name.startswith(root + "."):
            raise ModuleNotFoundError(name, name=name)
        return real(name, *args, **kwargs)
    return guarded


class OptionalDependencyTests(unittest.TestCase):
    def test_postgres_absent_is_typed_before_connection(self):
        source = pg_source.PostgresReadOnlySource("fixture-only", "fixture")
        with patch("builtins.__import__", side_effect=deny("psycopg")):
            with self.assertRaises(RuntimeError) as caught:
                source.connect()
        self.assertEqual(type(caught.exception).__name__, "PostgresSourceDependencyUnavailable")
        self.assertEqual(str(caught.exception), "POSTGRES_SOURCE_PSYCOPG_UNAVAILABLE")

    def test_postgres_present_keeps_read_only_and_identity(self):
        driver = Mock()
        conn = driver.connect.return_value
        conn.execute.return_value.fetchone.return_value = ("fixture",)
        with patch.dict("sys.modules", {"psycopg": driver}):
            source = pg_source.PostgresReadOnlySource("fixture-only", "fixture")
            self.assertIs(source.connect(), conn)
        driver.connect.assert_called_once_with("fixture-only", autocommit=True,
                                               options="-c default_transaction_read_only=on")
        self.assertIs(conn.autocommit, False)
        conn.execute.assert_called_once()

    def test_windows_missing_resume_dependency_closes_owned_job(self):
        kernel = Mock()
        kernel.CreateJobObjectW.return_value = 101
        kernel.OpenProcess.return_value = 202
        kernel.SetInformationJobObject.return_value = 1
        kernel.AssignProcessToJobObject.return_value = 1
        with patch.object(ctypes, "WinDLL", return_value=kernel, create=True), \
             patch.object(os, "name", "nt"), \
             patch("builtins.__import__", side_effect=deny("psutil")):
            with self.assertRaises(RuntimeError) as caught:
                windows_job.WindowsJob(123, resume_primary_thread=True)
        self.assertEqual(type(caught.exception).__name__, "WindowsJobDependencyUnavailable")
        self.assertEqual(str(caught.exception), "WINDOWS_JOB_PSUTIL_UNAVAILABLE")
        kernel.AssignProcessToJobObject.assert_called_once_with(101, 202)
        self.assertEqual([x.args for x in kernel.CloseHandle.call_args_list], [(101,), (202,)])
        kernel.ResumeThread.assert_not_called()

    def test_windows_no_resume_does_not_need_psutil(self):
        kernel = Mock()
        kernel.CreateJobObjectW.return_value = 101
        kernel.OpenProcess.return_value = 202
        kernel.SetInformationJobObject.return_value = 1
        kernel.AssignProcessToJobObject.return_value = 1
        with patch.object(ctypes, "WinDLL", return_value=kernel, create=True), \
             patch.object(os, "name", "nt"), \
             patch("builtins.__import__", side_effect=deny("psutil")):
            job = windows_job.WindowsJob(123, resume_primary_thread=False)
            job.close()
        kernel.ResumeThread.assert_not_called()
        self.assertEqual([x.args for x in kernel.CloseHandle.call_args_list], [(202,), (101,)])


if __name__ == "__main__":
    unittest.main()
