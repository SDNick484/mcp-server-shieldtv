"""``python -m shieldtv_mcp``: the same command line as the ``mcp-server-shieldtv`` script.

The service starts this way (deploy/alpine/run.sh). A console script's first line holds the path of
the interpreter it was installed with, so it stops working when its venv is moved; ``-m`` only
needs the interpreter it is run with.
"""

from .cli import main

main()
