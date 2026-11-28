%{!?pkg_rel:%global pkg_rel 1}

Name:           mihomo-desk
Version:        0.1.0
Release:        %{pkg_rel}%{?dist}
Summary:        Standalone Mihomo subscription, geodata, WebUI, and systemd service manager

License:        MIT
URL:            https://github.com/Jerroro/ci-images
Source0:        %{name}-%{version}.tar.gz

BuildArch:      noarch
BuildRequires:  python3-devel
BuildRequires:  systemd-rpm-macros

Requires:       python3
Requires:       systemd
Requires:       systemd-resolved
Suggests:       mihomo

%description
mihomo-desk manages Age-encrypted Mihomo root subscriptions (latest/stable
slots), verified Country.mmdb geodata, atomic static WebUI deployments, and a
hardened systemd service with automatic readiness verification and rollback.

%prep
%autosetup

%build
# Pure Python noarch package; nothing to compile.

%install
install -D -m 0755 mihomo_desk.py %{buildroot}%{_bindir}/mihomo-desk
install -D -m 0644 assets.json %{buildroot}%{_datadir}/mihomo-desk/assets.json
install -D -m 0644 config.example.json %{buildroot}%{_datadir}/mihomo-desk/config.example.json
install -D -m 0644 mihomo-desk.repo %{buildroot}%{_sysconfdir}/yum.repos.d/mihomo-desk.repo
install -D -m 0644 mihomo-desk.service %{buildroot}%{_unitdir}/mihomo-desk.service
install -D -m 0644 mihomo-desk-refresh.service %{buildroot}%{_unitdir}/mihomo-desk-refresh.service
install -D -m 0644 mihomo-desk-refresh.timer %{buildroot}%{_unitdir}/mihomo-desk-refresh.timer
install -d -m 0700 %{buildroot}%{_sysconfdir}/mihomo-desk
install -d -m 0700 %{buildroot}%{_sharedstatedir}/mihomo-desk
install -d -m 0700 %{buildroot}%{_sharedstatedir}/mihomo

%post
%systemd_post mihomo-desk.service mihomo-desk-refresh.timer

%preun
%systemd_preun mihomo-desk.service mihomo-desk-refresh.timer

%postun
%systemd_postun mihomo-desk.service mihomo-desk-refresh.timer

%files
%attr(0755,root,root) %{_bindir}/mihomo-desk
%dir %{_datadir}/mihomo-desk
%{_datadir}/mihomo-desk/assets.json
%{_datadir}/mihomo-desk/config.example.json
%config(noreplace) %{_sysconfdir}/yum.repos.d/mihomo-desk.repo
%{_unitdir}/mihomo-desk.service
%{_unitdir}/mihomo-desk-refresh.service
%{_unitdir}/mihomo-desk-refresh.timer
%dir %attr(0700,root,root) %{_sysconfdir}/mihomo-desk
%dir %attr(0700,root,root) %{_sharedstatedir}/mihomo-desk
%dir %attr(0700,root,root) %{_sharedstatedir}/mihomo

%changelog
* Sat Nov 28 2026 Jerroro <jerroro@users.noreply.github.com> - 0.1.0-1
- Initial Fedora noarch RPM packaging for mihomo-desk
