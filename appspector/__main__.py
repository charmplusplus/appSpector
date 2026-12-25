"""The `appspector` command, also `python3 -m appspector`: the shell, or the launcher window with --gui."""
import sys


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--gui" in argv:
        from .gui import main as gui_main
        return gui_main([a for a in argv if a != "--gui"])
    from .shell import main as shell_main
    return shell_main(argv)


if __name__ == "__main__":
    sys.exit(main())
