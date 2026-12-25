"""appSpector: watch a running Charm++ job from the laptop."""

import os
import sys

from ccsio import __version__           # one distribution, one version


def command_name(command, module):
    """What a usage line calls the program: the installed command if that is
    how it was started, else the python3 -m form."""
    started_as = os.path.splitext(os.path.basename(sys.argv[0]))[0]
    return command if started_as == command else "python3 -m " + module


def no_tkinter(error):
    """The message to stop with when a window cannot open for lack of tkinter."""
    return ("appspector: the launcher and viewer windows need tkinter, which %s does not have (%s). "
            "Install it (MacPorts: py%d%d-tkinter; Debian/Ubuntu: python3-tk) or use another Python."
            % (sys.executable, error, sys.version_info[0], sys.version_info[1]))
