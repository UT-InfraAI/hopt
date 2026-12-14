import ipaddress
import os
import subprocess
import unittest
import unittest.mock

from hopt import containers


class ContainerTests(unittest.TestCase):
    def run_args(self, language):
        with unittest.mock.patch("hopt.containers._docker") as docker, \
                unittest.mock.patch("hopt.containers.user_args", return_value=[]), \
                unittest.mock.patch("hopt.containers.ensure_image", return_value="img"):
            containers.start("h", "/repo", language)
        return next(c.args[0] for c in docker.call_args_list if c.args[0][0] == "run")

    def test_rust_builds_without_debug_info_or_incremental_caches(self):
        args = self.run_args("Rust")
        for setting in ("CARGO_PROFILE_DEV_DEBUG=0", "CARGO_PROFILE_TEST_DEBUG=0", "CARGO_INCREMENTAL=0"):
            self.assertEqual(args[args.index(setting) - 1], "-e")
        self.assertLess(args.index("CARGO_INCREMENTAL=0"), args.index("img"))

    def test_other_languages_get_no_build_env(self):
        self.assertNotIn("-e", self.run_args("Python"))

    def test_go_and_rust_login_shells_keep_the_image_path(self):
        # every command runs as `sh -lc`; Debian's /etc/profile would drop /usr/local/cargo/bin and /usr/local/go/bin
        for kind in ("go", "rust"):
            self.assertIn("/etc/profile.d/", containers.DOCKERFILES[kind])
            self.assertGreaterEqual(containers.IMAGE_VERSION[kind], 2)  # images built before the fix are rebuilt


class UserMappingTests(unittest.TestCase):
    def user_args(self, kind):
        side = RuntimeError("docker info failed") if kind is None else None
        with unittest.mock.patch("hopt.containers.daemon", return_value=kind, side_effect=side):
            return containers.user_args()

    def test_rootful_linux_runs_as_the_host_user_with_a_writable_home(self):
        args = self.user_args("rootful")
        self.assertEqual(args[:2], ["--user", f"{os.getuid()}:{os.getgid()}"])
        self.assertIn(f"HOME={containers.HOME}", args)

    def test_desktop_and_rootless_keep_root_since_they_map_ownership(self):
        self.assertEqual(self.user_args("desktop"), [])
        self.assertEqual(self.user_args("rootless"), [])

    def test_an_unknown_daemon_leaves_the_run_unchanged(self):
        self.assertEqual(self.user_args(None), [])

    def test_start_passes_the_mapping_before_the_image(self):
        with unittest.mock.patch("hopt.containers._docker") as docker, \
                unittest.mock.patch("hopt.containers.user_args", return_value=["--user", "1:2"]), \
                unittest.mock.patch("hopt.containers.ensure_image", return_value="img"):
            containers.start("h", "/repo", "Python")
        args = next(c.args[0] for c in docker.call_args_list if c.args[0][0] == "run")
        self.assertLess(args.index("--user"), args.index("img"))



class HostEndpointTests(unittest.TestCase):
    def endpoint(self, info, bridge="172.18.0.1 172.18.0.0/16\nfd00::1 fd00::/64\n", platform="linux", code=0):
        def docker(args, check=True, stdin=None):
            out = info if args[0] == "info" else bridge
            return subprocess.CompletedProcess(args, code, out, "Cannot connect to the Docker daemon")
        containers.host_endpoint.cache_clear()
        containers.daemon.cache_clear()
        self.addCleanup(containers.host_endpoint.cache_clear)
        self.addCleanup(containers.daemon.cache_clear)
        with unittest.mock.patch("hopt.containers._docker", side_effect=docker) as calls, \
                unittest.mock.patch("hopt.containers.sys.platform", platform):
            return containers.host_endpoint(), calls

    def test_macos_keeps_the_loopback_listener_without_asking_docker(self):
        endpoint, calls = self.endpoint("", platform="darwin")
        self.assertEqual(endpoint, ("127.0.0.1", "host.docker.internal", None))
        calls.assert_not_called()

    def test_docker_desktop_on_linux_also_forwards_host_docker_internal(self):
        endpoint, _ = self.endpoint('Docker Desktop|["name=seccomp,profile=unconfined","name=cgroupns"]')
        self.assertEqual(endpoint, ("127.0.0.1", "host.docker.internal", None))

    def test_rootful_linux_binds_the_bridge_gateway_and_admits_the_bridge_subnet(self):
        endpoint, _ = self.endpoint('Ubuntu 24.04.5 LTS|["name=apparmor","name=seccomp,profile=builtin"]')
        self.assertEqual(endpoint, ("172.18.0.1", "172.18.0.1", (ipaddress.ip_network("172.18.0.0/16"),)))

    def test_rootless_binds_the_hosts_primary_address_and_admits_only_itself(self):
        with unittest.mock.patch("hopt.containers.socket.socket") as sock:
            sock.return_value.__enter__.return_value.getsockname.return_value = ("192.0.2.7", 40000)
            endpoint, _ = self.endpoint('Ubuntu 24.04.5 LTS|["name=seccomp,profile=builtin","name=rootless"]')
        self.assertEqual(endpoint, ("192.0.2.7", "192.0.2.7", (ipaddress.ip_network("192.0.2.7/32"),)))
        self.assertNotEqual(endpoint[0], "0.0.0.0")

    def test_an_unreachable_daemon_is_an_error_not_a_guess(self):
        with self.assertRaisesRegex(RuntimeError, "docker info failed"):
            self.endpoint("", code=1)


if __name__ == "__main__":
    unittest.main()
