import sys

if "--gui" in sys.argv[1:]:
    from .gui import main
    argv = [a for a in sys.argv[1:] if a != "--gui"]
    sys.exit(main(argv))
else:
    from .shell import main
    sys.exit(main())
