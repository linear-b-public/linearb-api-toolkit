"""
Root conftest.py — ensures the repo root is on sys.path so all imports work
whether tests are run from the repo root or from within the tests/ directory.
"""
import sys
import os

sys.path.insert(0, os.path.dirname(__file__))
