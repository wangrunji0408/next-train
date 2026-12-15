#!/usr/bin/env python3
"""Check whether the operators' timetable images differ from the local copy.

This is a convenient wrapper around ``download_timetables.py --check``.
It does not download or modify anything.
"""
import sys

from download_timetables import main

if __name__ == "__main__":
    raise SystemExit(main(["--check", *sys.argv[1:]]))
