"""A test's Docker container that ends with the test process.

A container started with `docker run -d` outlives a test process that dies before its tearDown (a SIGKILL, a crash,
the runner ending the job): it sleeps on until its command ends. Here the container's main process reads its stdin
instead, and stdin is a pipe that only this process holds (`docker run -i`, which closes the container's stdin when
its one client goes). However this process ends, the pipe closes or the client goes, the main process reads end of
file and exits, and --rm removes the container."""
import subprocess


def start(run_args, shell):
    """Starts `docker run -i --rm RUN_ARGS... SHELL -c '...'` (RUN_ARGS: the options and the image; SHELL: the
    container's sh) and returns the docker client's process once the container runs: its main process prints "up",
    then waits for end of file on stdin. The client's stdin is a pipe held by this process alone (close on exec)."""
    proc = subprocess.Popen(["docker", "run", "-i", "--rm", *run_args, shell, "-c", "echo up; exec cat >/dev/null"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    line = proc.stdout.readline()
    if line != b"up\n":
        proc.kill()
        err = proc.stderr.read().decode(errors="replace")
        proc.wait()
        raise RuntimeError(f"docker run did not start the container: {line!r} {err.strip()}")
    return proc


def stop(proc, name):
    """Stops the container NAME at once and waits for its client PROC to exit."""
    subprocess.run(["docker", "stop", "-t", "0", name], capture_output=True)
    proc.stdin.close()
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    proc.stdout.close()
    proc.stderr.close()
