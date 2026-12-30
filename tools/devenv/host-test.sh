# tools/dev test: tools/devenv/test.py, in the container.
dev_ready
# The tests mount images through loop devices. A container only has the ones that were there when it started, and on a
# desktop snaps hold the first ones: so 16 free ones are made first. An unused one costs nothing and goes at a restart.
docker run --rm --init --privileged --network none --entrypoint python3 "$IMAGE" -I -c '
import fcntl, glob, os
free = sum(not os.path.exists(d + "/loop/backing_file") for d in glob.glob("/sys/block/loop*"))
with open("/dev/loop-control") as control:
    for _ in range(16 - free):
        fcntl.ioctl(control, 0x4C80, -1)  # LOOP_CTL_ADD: the next number
' || echo "tools/dev: no more loop devices could be made: tests that mount an image may fail" >&2
dev_run python3 -I "$ENVDIR/test.py" "$@"
