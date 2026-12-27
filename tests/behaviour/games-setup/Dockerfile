# Host tests of the first boot's GAMES setup (tests/behaviour/test_games_setup.py): loop devices, fsck.fat,
# sfdisk, mtools and e2fsprogs (mkfs.ext4, e2fsck). The scripts under test run under the pinned BusyBox, copied in
# at run time.
FROM debian@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2
RUN apt-get update && apt-get install -y --no-install-recommends dosfstools e2fsprogs fdisk mtools \
    && rm -rf /var/lib/apt/lists/*
