#!/usr/bin/env python3
"""Compatibility entry point; all ranking logic lives in tools/weekly_awards.py."""
import runpy
import sys
from pathlib import Path

if __name__ == '__main__':
    tools = Path(__file__).resolve().parent / 'tools'
    sys.path.insert(0, str(tools))
    runpy.run_path(str(tools / 'weekly_awards.py'), run_name='__main__')
