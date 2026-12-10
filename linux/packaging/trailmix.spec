# RPM for trailmix (Linux port). Build with `make rpm` in linux/: it archives
# the committed HEAD of this repository and passes commit, commitdate and rel
# (release, default 1) to rpmbuild, so this file needs no edit per build.
#
# onnxruntime, numpy and PyGObject come from Fedora (PyPI onnxruntime may have
# no wheels for the system Python); the remaining pure-Python deps (onnx-asr,
# huggingface-hub, ...) are bundled in a venv under /opt/trailmix, pinned by
# uv.lock. Building needs network access (uv downloads wheels) and uv on PATH.

%{!?commit:%{error:commit not defined: build with `make rpm`}}
%{!?commitdate:%{error:commitdate not defined: build with `make rpm`}}
%global shortcommit %(c=%{commit}; echo ${c:0:7})
%global appdir      /opt/trailmix

# Bundled wheels may carry native code (hf-xet): no debuginfo, no build-id
# links that could clash with system packages, no automatic deps from the venv.
%global debug_package %{nil}
%global _build_id_links none
AutoReqProv:    no

Name:           trailmix
Version:        0.1.0^%{commitdate}git%{shortcommit}
Release:        %{?rel}%{!?rel:1}%{?dist}
Summary:        Record and transcribe meetings and webinars on-device
License:        FSL-1.1-MIT
URL:            https://github.com/onertipaday/trailmix
Source0:        trailmix-%{shortcommit}.tar.gz
ExclusiveArch:  x86_64

BuildRequires:  python3-devel
# uv must be on PATH at build time (not required as a package: often installed per user).
BuildRequires:  desktop-file-utils

Requires:       python(abi) = %{python3_version}
Requires:       python3-onnxruntime
Requires:       python3-numpy >= 2.0
Requires:       python3-gobject
Requires:       libayatana-appindicator-gtk3
Requires:       /usr/bin/ffmpeg
Requires:       /usr/bin/pactl
Requires:       pipewire-gstreamer
Recommends:     gstreamer1-plugins-bad-free
Recommends:     xdg-desktop-portal-gnome
Recommends:     gnome-shell-extension-appindicator
Recommends:     libnotify

%description
A tray app that records the microphone and the computer audio as separate
tracks (optionally with screen or window video) and transcribes them locally
with Parakeet TDT 0.6B v3 via onnx-asr. Linux port of stephenturner/trailmix.

%prep
%autosetup -n trailmix-%{commit}

%build
cd linux
# Lock pins minus onnxruntime and numpy (and anything only they pull in),
# which come from Fedora.
uv export --frozen --no-dev --no-emit-project --no-hashes \
    --format requirements-txt --prune onnxruntime --prune numpy \
    -o ../bundled-requirements.txt
uv build --wheel --out-dir ../dist

%install
export UV_PYTHON_DOWNLOADS=never
uv venv --relocatable --system-site-packages --python %{python3} \
    %{buildroot}%{appdir}
uv pip install --python %{buildroot}%{appdir}/bin/python --no-deps --link-mode copy \
    -r bundled-requirements.txt dist/trailmix-*.whl
# Activation scripts carry the buildroot path and are not needed.
rm -f %{buildroot}%{appdir}/bin/activate*
# Fail now if a build path leaked into the venv.
! grep -rlI --exclude='*.pyc' '%{buildroot}' %{buildroot}%{appdir}

install -d %{buildroot}%{_bindir}
ln -s %{appdir}/bin/trailmix %{buildroot}%{_bindir}/trailmix
sed 's|@BIN@|%{_bindir}/trailmix|' linux/packaging/trailmix.desktop > trailmix.desktop
desktop-file-install --dir=%{buildroot}%{_datadir}/applications trailmix.desktop
install -Dpm 0644 bundled-requirements.txt %{buildroot}%{_docdir}/%{name}/bundled-requirements.txt

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/trailmix.desktop
# The bundled venv must import with Fedora's onnxruntime/numpy.
if %{python3} -c 'import onnxruntime' 2>/dev/null; then
    %{buildroot}%{appdir}/bin/python -c 'import onnx_asr, huggingface_hub, trailmix.cli'
else
    echo "import check skipped: python3-onnxruntime not installed on the build host"
fi

%files
%license LICENSE
%doc linux/README.md
%{_docdir}/%{name}/bundled-requirements.txt
%{appdir}
%{_bindir}/trailmix
%{_datadir}/applications/trailmix.desktop

%changelog
# Builds are versioned by `make rpm` from the commit; entries mark packaging changes only.
* Thu Dec 10 2026 onertipaday <115576+onertipaday@users.noreply.github.com>
- Spec kept in the repository; version and source come from the commit (make rpm)

* Thu Dec 10 2026 onertipaday <115576+onertipaday@users.noreply.github.com> - 0.1.0^20261210gita47c415-1
- Built from branch fix/flat-model-dir: model loaded from hard links (onnxruntime 1.26)

* Thu Dec 10 2026 onertipaday <115576+onertipaday@users.noreply.github.com> - 0.1.0^20261205git119ea15-1
- Local package from the linux branch; onnxruntime from Fedora for Python 3.15
