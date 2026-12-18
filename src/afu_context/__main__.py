"""Module entry point so detached workers can run via ``python -m afu_context``."""

from afu_context.cli import main

raise SystemExit(main())
