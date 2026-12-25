# RetroArch's configure options. Sourced (POSIX sh) by packages/retroarch/build.sh: ra_flags ship prints
# the options of the shipping build, the pinned source and patches; RA_MAKE is what make gets.

# Off: no such hardware, library or service on this device.
RA_NEVER="--disable-x11 --disable-wayland --disable-xrandr --disable-xinerama --disable-xshm --disable-xvideo \
 --disable-sdl --disable-sdl2 --disable-qt --disable-vulkan --disable-opengl --disable-opengl1 \
 --enable-opengles --enable-opengles3 --enable-egl --enable-kms \
 --enable-alsa --disable-pulse --disable-oss --disable-al --disable-jack --disable-rsound --disable-roar \
 --disable-tinyalsa --disable-audioio --disable-pipewire \
 --disable-udev --disable-libusb --disable-dbus --disable-systemd \
 --disable-ffmpeg --disable-freetype --disable-cg --disable-v4l2 --disable-videoprocessor \
 --disable-discord --disable-wifi --disable-cdrom --disable-crtswitchres \
 --disable-sixel --disable-caca --disable-parport --disable-blissbox --disable-lua --disable-rpiled \
 --disable-test_drivers --disable-update_cores --disable-update_core_info --disable-materialui"

# The build's groups.
# net: networking, TLS, RetroAchievements, the online updater (not the core updater), netplay
# discovery, the network gamepad, commands, AI service. TLS is RetroArch's built-in BearSSL,
# which checks certificates against /etc/ssl/certs/ca-certificates.crt; never its built-in
# Mbed TLS, which accepts any certificate. To swap the TLS
# library, change RA_TLS only.
RA_TLS="--enable-ssl --disable-systemmbedtls --disable-builtinmbedtls --enable-builtinbearssl"
RA_GROUP_NET="--enable-networking --enable-netplaydiscovery --enable-networkgamepad --enable-ifinfo \
 $RA_TLS --enable-command \
 --enable-cheevos --enable-translate --enable-online_updater --enable-update_assets"
# slang: the slang shader pipeline and the glcore video driver it needs (GLES 3 here).
RA_GROUP_SLANG="--enable-opengl_core --enable-shaderpipeline --enable-slang --enable-builtinglslang \
 --enable-spirv_cross"
# rest: content formats, images, play features, filters.
RA_GROUP_REST="--enable-7zip --enable-builtinflac --enable-chd --enable-zstd \
 --enable-stb_image --enable-imageviewer --enable-rpng --enable-rjpeg --enable-rbmp --enable-rtga \
 --enable-libretrodb --enable-overlay --enable-cheats --enable-rewind --enable-bsv_movie --enable-runahead \
 --enable-accessibility --enable-screenshots --enable-microphone \
 --enable-video_filter --enable-dsp_filter --enable-patch --disable-xdelta"

# ui: RGUI (on this screen the menu worth having; no Ozone or XMB), on-screen widgets, the fonts they draw with,
# menu languages, menu sounds.
RA_GROUP_UI_SHIP="--enable-rgui --disable-xmb --disable-ozone --enable-gfx_widgets --enable-stb_font --enable-langextra \
 --enable-audiomixer --enable-dr_mp3 --enable-stb_vorbis --enable-ibxm --enable-rwav"

# Cloud Sync off: Makefile.common turns it on for every Linux build, and configure has no option for it. It keeps one
# record for the save folder, and each system has a folder of its own here: after a game of one system, the saves of
# every other would count as deleted.
RA_MAKE="HAVE_CLOUDSYNC=0"

ra_flags() {
  case "$1" in
    ship) echo "$RA_NEVER $RA_GROUP_NET $RA_GROUP_SLANG $RA_GROUP_UI_SHIP $RA_GROUP_REST" ;;
    *) echo "unknown RetroArch variant: $1" >&2; return 1 ;;
  esac
}
