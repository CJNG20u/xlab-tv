%global appid io.github.cjng20u.xstreamlab
%global pympv_ver 1.0.8

Name:           xstreamlab
Version:        0.3.8
Release:        1%{?dist}
Summary:        xStreamLab
License:        Proprietary
URL:            https://github.com/CJNG20u
BuildArch:      noarch
# Renamed from xlab-tv: installing this replaces it (data moves on first start).
Obsoletes:      xlab-tv < 0.3.0
Provides:       xlab-tv = %{version}-%{release}
Source0:        %{name}-%{version}.tar.gz
# python-mpv is not shipped as a matching Fedora package everywhere, so its
# pure-Python wheel is bundled and installed into a private vendor dir.
Source1:        python_mpv-%{pympv_ver}-py3-none-any.whl

BuildRequires:  python3
BuildRequires:  python3-pip
BuildRequires:  desktop-file-utils

Requires:       python3
Requires:       python3-gobject
Requires:       gtk4
Requires:       libadwaita
Requires:       mpv-libs
Requires:       python3-requests
Requires:       python3-lxml
Requires:       python3-pip
Requires:       libcec
Requires:       hicolor-icon-theme
Requires:       polkit
Recommends:     /usr/bin/ffmpeg
Recommends:     yt-dlp

%description
xStreamLab is a GTK4/libadwaita IPTV player for the living room: TV Guide,
movies and series, recordings, Multiview and HDMI-CEC remote support.

%prep
%autosetup -n %{name}-%{version}

%build
# Pure Python, nothing to build.

%install
install -d %{buildroot}%{_datadir}/%{name}
cp -a src %{buildroot}%{_datadir}/%{name}/
find %{buildroot}%{_datadir}/%{name} -name '__pycache__' -prune -exec rm -rf {} +

python3 -m pip install --no-deps --no-index --no-compile --disable-pip-version-check \
    --target %{buildroot}%{_datadir}/%{name}/vendor %{SOURCE1}
rm -rf %{buildroot}%{_datadir}/%{name}/vendor/bin

install -Dm0755 packaging/xstreamlab %{buildroot}%{_bindir}/xstreamlab
install -Dm0755 packaging/xstreamlab-setup-codecs %{buildroot}%{_bindir}/xstreamlab-setup-codecs
# Old command names keep working.
ln -s xstreamlab %{buildroot}%{_bindir}/xlab-tv
ln -s xstreamlab-setup-codecs %{buildroot}%{_bindir}/xlab-tv-setup-codecs
install -d %{buildroot}%{_datadir}/%{name}/logos
install -m0644 packaging/logos/*.svg %{buildroot}%{_datadir}/%{name}/logos/
install -Dm0644 packaging/%{appid}.desktop %{buildroot}%{_datadir}/applications/%{appid}.desktop
install -Dm0644 packaging/%{appid}.svg %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/%{appid}.svg

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/%{appid}.desktop
PYTHONPATH=%{buildroot}%{_datadir}/%{name}/vendor python3 -c "import ast,sys; ast.parse(open(sys.argv[1]).read())" \
    %{buildroot}%{_datadir}/%{name}/vendor/mpv.py

%post
touch --no-create %{_datadir}/icons/hicolor &>/dev/null || :
gtk-update-icon-cache -q %{_datadir}/icons/hicolor &>/dev/null || :
update-desktop-database -q %{_datadir}/applications &>/dev/null || :

%postun
touch --no-create %{_datadir}/icons/hicolor &>/dev/null || :
gtk-update-icon-cache -q %{_datadir}/icons/hicolor &>/dev/null || :
update-desktop-database -q %{_datadir}/applications &>/dev/null || :

%files
%{_bindir}/xstreamlab
%{_bindir}/xstreamlab-setup-codecs
%{_bindir}/xlab-tv
%{_bindir}/xlab-tv-setup-codecs
%{_datadir}/%{name}/
%{_datadir}/applications/%{appid}.desktop
%{_datadir}/icons/hicolor/scalable/apps/%{appid}.svg

%changelog
* Mon Nov 30 2026 xlab <packager@xlabserver.com> - 0.3.8-1
- Launcher: same categories as xCinemaLab so it is listed under Multimedia

* Sun Nov 29 2026 xlab <packager@xlabserver.com> - 0.3.7-1
- Play streams that need playlist headers (#EXTVLCOPT, #EXTHTTP, #KODIPROP, url|User-Agent=)

* Sun Nov 29 2026 xlab <packager@xlabserver.com> - 0.3.6-1
- More fallback user agents for IPTV panels that block the default one
- Remote button layout renamed to Modern

* Sun Nov 29 2026 xlab <packager@xlabserver.com> - 0.3.5-1
- Ask before exiting while recordings run; PIN lock switches flip back on a wrong PIN
- GitHub Actions: tests on every push, RPM release on version tags

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.3.4-1
- Route remote BACK through the active dialog and dismiss open drop-downs first

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.3.3-1
- Pop-up windows listen for BACK themselves (fix: BACK did not close them)

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.3.2-1
- BACK closes every pop-up window (also from text fields and open drop-downs)

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.3.1-1
- App icon: Signal screen logo

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.3.0-1
- Renamed to xStreamLab (new icon); BACK twice to exit; Stalker movies, series and
  catch-up; richer movie pages with backdrop, rating, cast and trailer

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.2.5-1
- Button remapping, auto frame rate, audio passthrough, external player

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.2.4-1
- Stalker / Ministra portal playlists (portal URL + MAC)

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.2.3-1
- Multiview: up to four live channels at once

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.2.2-1
- Parental PIN and locks, profiles (incl. restricted kids profile), backup and restore

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.2.1-1
- Settings as a right-side panel with sections; Appearance options

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.2.0-1
- Modern remote layout, recently watched strip, more quick actions, My List, Recordings in menu

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.1.9-1
- Reminders (ask or auto-switch), recording with ffmpeg (now / scheduled), timeshift

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.1.8-1
- Multiple EPG sources per playlist, guide time offset, logos from EPG or a local folder

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.1.7-1
- Channel & group editing: rename, reorder, hide/unhide, custom groups

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.1.6-1
- Settings screen: decoder, buffer size, audio delay, sleep timer, auto-refresh
- Universal search: channels, guide shows, movies and series

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.1.5-1
- D-pad Right now goes to the next channel; last-channel recall moved to R / Yellow / Previous Channel

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.1.4-1
- Offer to install missing H.264/HEVC codecs (xlab-tv-setup-codecs)

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.1.3-1
- Use GSK_RENDERER=gl (ngl was renamed in GTK 4.18)

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.1.2-1
- Fix black video with sound: use GTK GL renderer and copy-back hwdec

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.1.1-1
- Fix HTTP 884 when importing M3U playlists; fall back to Xtream login
- Edit playlists in the Playlist Manager

* Sat Nov 28 2026 xlab <186763274+CJNG20u@users.noreply.github.com> - 0.1.0-1
- Initial package
