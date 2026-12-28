# cli/fleetkit_cli/activate.sh on a real NixOS, driven as prove.py drives it
# (a script on a new connection each time). The new systems are specialisations.
# Two tests, `back` and `stay`, so that they run side by side.
#   nix build --impure --expr 'import ./tests/activate.nix (builtins.getFlake (toString ./.))'
# Not a gate: it needs KVM.
kit:
let
  pkgs = import kit.inputs.nixpkgs { system = "x86_64-linux"; };
in
builtins.mapAttrs
  (
    part: cases:
    pkgs.testers.runNixOSTest {
      name = "fleetkit-activate-${part}";
      nodes.deployer = { };
      nodes.host =
        { lib, ... }:
        {
          imports = [ ../nixos/deploy.nix ];
          # The test driver's own console stays; the network is what breaks.
          specialisation =
            lib.mapAttrs
              (name: c: {
                configuration = lib.mkMerge [
                  {
                    environment.etc.which.text = name;
                    fleetkit.deploy.checkTimeout = 15;
                    fleetkit.deploy.confirmTimeout = 15;
                  }
                  c
                ];
              })
              {
                good.fleetkit.deploy.checks.which.script = "grep -q good /etc/which";
                # Exits without an error, and does not work.
                broken.fleetkit.deploy.checks.http.script = "echo port 80 is closed; exit 1";
                unit.systemd.services.dies = {
                  wantedBy = [ "multi-user.target" ];
                  serviceConfig.Type = "oneshot";
                  script = "exit 3";
                };
                loop.systemd.services.loops = {
                  wantedBy = [ "multi-user.target" ];
                  serviceConfig.Restart = "always";
                  serviceConfig.RestartSec = 5;
                  script = "sleep 2; exit 1"; # late enough for the activation to call it started
                };
                # Works, says its own checks, and nobody can reach it.
                cutoff.networking.firewall.extraCommands = "ip46tables -I nixos-fw 1 -i eth1 -j DROP";
                newdata = {
                  fleetkit.deploy.rollback = false;
                  fleetkit.deploy.checks.data.script = "exit 1";
                };
              };
        };
      testScript = ''
        import time
        start_all()
        host.wait_for_unit("multi-user.target")
        deployer.wait_for_unit("multi-user.target")
        old = host.succeed("readlink -e /run/current-system").strip()
        host.succeed("mkdir -p -m 700 /run/fleetkit; cp ${../cli/fleetkit_cli/activate.sh} /run/fleetkit/a.sh")
        live = lambda: host.succeed("readlink -e /run/current-system").strip()
        profile = lambda: host.succeed("readlink -e /nix/var/nix/profiles/system || true").strip()
        top = lambda name: host.succeed(f"readlink -e {old}/specialisation/{name}").strip()
        ran = [0]

        def idle():
            host.wait_until_fails("systemctl list-units --plain --no-legend 'fleetkit-activate*' | grep .", timeout=60)

        def trial(name, settle=True):
            ran[0] += 1
            host.succeed(f"cp /run/fleetkit/a.sh /run/fleetkit/{name}{ran[0]}.sh")
            run = f"bash /run/fleetkit/{name}{ran[0]}.sh"
            print(host.succeed(f"{run} start {name}{ran[0]} {top(name)}"))
            said = ""
            for _ in range(60):
                # Not settling: only look, as a deployer that cannot connect would not even do.
                said = host.succeed(f"{run} settle {name}{ran[0]} 5" if settle
                                    else f"echo fleetkit:$(cat /run/fleetkit/{name}{ran[0]}.state)").strip()
                if said.split()[0] in ("fleetkit:healthy", "fleetkit:unhealthy", "fleetkit:rolled-back", "fleetkit:rollback-failed"):
                    break
                time.sleep(1)
            print(said)
            idle()
            return said

      ''
      + cases;
    }
  )
  {
    back = ''
      idle()
      with subtest("a failed check returns to the previous system"):
          before = profile()
          said = trial("broken")
          assert said.startswith("fleetkit:rolled-back") and "(exit 1): port 80 is closed" in said, said
          assert live() == old and profile() == before

      idle()
      with subtest("so does a unit that fails"):
          assert trial("unit").startswith("fleetkit:rolled-back")
          assert live() == old

      idle()
      with subtest("and one that keeps crashing, which systemd never calls failed"):
          said = trial("loop")
          assert said.startswith("fleetkit:rolled-back") and "loops.service" in said, said

      idle()
      with subtest("a host that nobody reaches returns by itself"):
          deployer.succeed("ping -c1 -W2 host")
          name = "cutoff"
          host.succeed("cp /run/fleetkit/a.sh /run/fleetkit/c.sh")
          host.succeed(f"bash /run/fleetkit/c.sh start c {top(name)}")
          host.wait_until_succeeds("grep -q waiting /run/fleetkit/c.state")
          deployer.fail("ping -c1 -W2 host")
          host.wait_until_succeeds("grep -q rolled-back /run/fleetkit/c.state", timeout=90)
          deployer.wait_until_succeeds("ping -c1 -W2 host")
          assert live() == old
    '';
    stay = ''
      idle()
      with subtest("an activation that is killed returns too"):
          host.succeed(f"cp /run/fleetkit/a.sh /run/fleetkit/k.sh; bash /run/fleetkit/k.sh start k {top('good')}")
          host.wait_until_succeeds("grep -q waiting /run/fleetkit/k.state")
          host.succeed("systemctl stop fleetkit-activate.service")
          host.wait_until_succeeds("grep 'rolled-back .*stopped before it ended' /run/fleetkit/k.state", timeout=60)
          assert live() == old

      idle()
      with subtest("a second activation is refused while one runs"):
          host.succeed(f"cp /run/fleetkit/a.sh /run/fleetkit/x.sh; bash /run/fleetkit/x.sh start x {top('good')}")
          assert "fleetkit:busy" in host.succeed(f"cp /run/fleetkit/a.sh /run/fleetkit/y.sh; bash /run/fleetkit/y.sh start y {top('good')}")
          host.succeed("systemctl stop fleetkit-activate.service")
          host.wait_until_succeeds("grep rolled-back /run/fleetkit/x.state", timeout=60)

      idle()
      with subtest("a good system stays, and only then is the profile"):
          said = trial("good")
          assert said.startswith("fleetkit:healthy"), said
          assert live() == profile() != old

      idle()
      with subtest("the same system again is healthy without an activation"):
          host.succeed(f"cp /run/fleetkit/a.sh /run/fleetkit/s.sh; bash /run/fleetkit/s.sh start s {live()}")
          host.wait_until_succeeds("bash /run/fleetkit/s.sh settle s 5 | grep fleetkit:healthy")

      idle()
      with subtest("a release that changes its data does not go back"):
          said = trial("newdata")
          assert said.startswith("fleetkit:unhealthy"), said
          assert live() == profile() and "newdata" in host.succeed("cat /etc/which")
    '';
  }
