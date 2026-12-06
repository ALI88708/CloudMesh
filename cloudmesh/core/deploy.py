import os
import re
import shlex
import tempfile

from cloudmesh.core.osprofile import get_profile

_SAFE_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+%:@/-]{0,127}$")


def _validate_package(package):
    if not isinstance(package, str) or not _SAFE_PACKAGE_RE.fullmatch(package):
        raise ValueError(f"Invalid package name: {package!r}")
    return package


class PackageDeployer:
    def __init__(self, server_manager):
        self.server_mgr = server_manager
        self._detect_cmds = {
            "apt": "apt list --installed 2>/dev/null | grep -qF -- '{pkg}' && echo installed || echo not_installed",
            "yum": "rpm -q {pkg} >/dev/null 2>&1 && echo installed || echo not_installed",
            "brew": "brew list {pkg} >/dev/null 2>&1 && echo installed || echo not_installed",
            "pkg": "pkg info -e {pkg} >/dev/null 2>&1 && echo installed || echo not_installed",
            "pkg_add": "pkg_info -e {pkg} >/dev/null 2>&1 && echo installed || echo not_installed",
            "choco": "choco list --local-only {pkg} >/dev/null 2>&1 && echo installed || echo not_installed",
            "winget": "winget list --name {pkg} >/dev/null 2>&1 && echo installed || echo not_installed",
        }
        self._install_cmds = {
            "apt": "{priv} apt update && {priv} apt install -y {pkg}",
            "yum": "{priv} yum install -y {pkg}",
            "brew": "brew install {pkg}",
            "pkg": "{priv} pkg install -y {pkg}",
            "pkg_add": "{priv} pkg_add {pkg}",
            "choco": "choco install {pkg} -y",
            "winget": "winget install --name {pkg} --accept-source-agreements",
        }

    def _profile_for(self, server_name):
        info = self.server_mgr.get_server_info(server_name) or {}
        return get_profile(info.get("os_type"))

    def _privilege_cmd(self, server_name):
        for tool in ("sudo", "doas"):
            result = self.server_mgr.execute(
                server_name, f"which {tool} >/dev/null 2>&1 && echo {tool} || echo none"
            )
            if tool in result.get("stdout", ""):
                return tool
        return ""

    def _detect_package_manager(self, server_name):
        info = self.server_mgr.get_server_info(server_name)
        os_type = info.get("os_type", "linux")

        if os_type == "windows":
            result = self.server_mgr.execute(server_name, "where choco >nul 2>&1 && echo choco || where winget >nul 2>&1 && echo winget || echo none")
            if "choco" in result.get("stdout", ""):
                return "choco"
            elif "winget" in result.get("stdout", ""):
                return "winget"
            return None

        candidates = ["apt", "yum", "brew"]
        if os_type in ("freebsd", "openbsd", "netbsd"):
            candidates = ["pkg", "pkg_add"]
        for mgr in candidates:
            result = self.server_mgr.execute(server_name, f"which {mgr} >/dev/null 2>&1 && echo {mgr} || echo none")
            if mgr in result.get("stdout", ""):
                return mgr
        return None

    def check_installed(self, server_name, package):
        pkg = _validate_package(package)
        mgr = self._detect_package_manager(server_name)
        if mgr is None:
            return None
        cmd = self._detect_cmds.get(mgr, "").format(pkg=pkg)
        result = self.server_mgr.execute(server_name, cmd)
        return "installed" in result.get("stdout", "")

    def install(self, server_name, package):
        pkg = _validate_package(package)
        mgr = self._detect_package_manager(server_name)
        if mgr is None:
            return {"success": False, "error": "No package manager found"}
        cmd = (
            self._install_cmds.get(mgr, "")
            .format(priv=self._privilege_cmd(server_name), pkg=pkg)
            .strip()
        )
        result = self.server_mgr.execute(server_name, cmd)
        return {
            "success": result["exit_code"] == 0,
            "output": result["stdout"],
            "error": result["stderr"] if result["exit_code"] != 0 else None,
        }

    def install_on_all(self, package):
        results = {}
        for name in self.server_mgr.list_servers():
            try:
                installed = self.check_installed(name, package)
                if installed:
                    results[name] = {"success": True, "message": "Already installed"}
                else:
                    result = self.install(name, package)
                    results[name] = result
            except Exception as e:
                results[name] = {"success": False, "error": str(e)}
        return results

    def install_python(self, server_names=None):
        if server_names is None:
            server_names = self.server_mgr.list_servers()

        results = {}
        for name in server_names:
            try:
                result = self.install(name, self._profile_for(name).python_package())
                results[name] = result
            except Exception as e:
                results[name] = {"success": False, "error": str(e)}
        return results

    def install_nodejs(self, server_names=None):
        if server_names is None:
            server_names = self.server_mgr.list_servers()

        results = {}
        for name in server_names:
            try:
                result = self.install(name, self._profile_for(name).nodejs_package())
                results[name] = result
            except Exception as e:
                results[name] = {"success": False, "error": str(e)}
        return results

    def run_script(self, server_name, script_content, script_name="cloudmesh_script.sh"):
        safe_name = os.path.basename(str(script_name or "").replace("\\", "/"))
        if not safe_name or safe_name in (".", "..") or any(
            ch in safe_name for ch in ("\n", "\r", "\x00")
        ):
            raise ValueError(f"Invalid script name: {script_name!r}")

        info = self.server_mgr.get_server_info(server_name)
        os_type = info.get("os_type", "linux")

        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="cloudmesh-script-",
            suffix=f"-{safe_name}",
            delete=False,
        ) as f:
            f.write(script_content)
            local_tmp = f.name

        try:
            from .transfer import FileTransfer
            transfer = FileTransfer(self.server_mgr)

            if os_type == "windows":
                remote_path = f"C:\\temp\\{safe_name}"
                self.server_mgr.execute(server_name, "mkdir C:\\temp 2>nul")
                transfer.upload(server_name, local_tmp, remote_path)
                result = self.server_mgr.execute(server_name, remote_path)
            else:
                shell = get_profile(os_type).script_shell()
                remote_path = f"/tmp/{safe_name}"  # nosec B108 -- remote path on target server
                quoted_remote = shlex.quote(remote_path)
                transfer.upload(server_name, local_tmp, remote_path)
                self.server_mgr.execute(server_name, f"chmod +x {quoted_remote}")
                result = self.server_mgr.execute(server_name, f"{shell} {quoted_remote}")

            return {
                "success": result["exit_code"] == 0,
                "output": result["stdout"],
                "error": result["stderr"] if result["exit_code"] != 0 else None,
            }
        finally:
            if os.path.exists(local_tmp):
                os.remove(local_tmp)
