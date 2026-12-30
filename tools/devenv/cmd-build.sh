# tools/dev build: tools/devenv/build.py, in the container.
exec python3 -I "$(dirname "$0")/build.py" "$@"
