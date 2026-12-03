"""PaperPlane's boot modules: the only per-chip code of the image build. Each writes BOOT
and the loader range for the devices of its family (chips/<chip>/chip.json family): bootini.py (rk3326-bootini, the
A10 Mini V4 and the R36S: boot.ini and U-Boot), extlinux.py (h700-extlinux, the RG SP and the RG34XX: extlinux.conf
and the sunxi loader). The root, the build id and the rest are image/root.py's and image/pipeline.py's."""
