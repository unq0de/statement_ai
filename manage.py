#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""
import os
import sys


def main():
    """Run administrative tasks."""
    if sys.argv[1:2] == ['test']:
        # Never run tests against the configured (possibly hosted) database.
        os.environ['DJANGO_SETTINGS_MODULE'] = 'statement_ai.settings_test'
    else:
        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'statement_ai.settings')
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc
    execute_from_command_line(sys.argv)


if __name__ == '__main__':
    main()
