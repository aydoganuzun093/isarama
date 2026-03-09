import sys

from isarama.app import start_application


if __name__ == "__main__":
    start_application(open_browser="--no-open" not in sys.argv[1:])
