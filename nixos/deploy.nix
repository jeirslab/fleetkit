# What a guest says about proving its own deployment (docs/pulumi.md, "Proven
# deployments"). Read on the host by cli/fleetkit_cli/activate.sh. Nothing is
# written to /etc while everything is at its default, so a host that declares
# none of this keeps the system it has.
{
  config,
  lib,
  pkgs,
  options,
  ...
}:
let
  cfg = config.fleetkit.deploy;
  changed = lib.any (o: cfg.${o} != options.fleetkit.deploy.${o}.default) [
    "rollback"
    "checkTimeout"
    "confirmTimeout"
  ];
in
{
  options.fleetkit.deploy = {
    checks = lib.mkOption {
      default = { };
      description = "Commands that say whether this system works, run on the host as root after it is activated. All must exit 0, twice in a row.";
      type = lib.types.attrsOf (
        lib.types.submodule {
          options = {
            script = lib.mkOption {
              type = lib.types.lines;
              description = "Shell script; what it prints is reported, so it must print no secret.";
            };
            timeout = lib.mkOption {
              type = lib.types.ints.positive;
              default = 30;
              description = "Seconds one run may take.";
            };
          };
        }
      );
    };
    rollback = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Return to the previous system by itself when the new one fails its checks or cannot be reached. Set false for a release that changes the format of its data: the previous version could not read it.";
    };
    checkTimeout = lib.mkOption {
      type = lib.types.ints.positive;
      default = 120;
      description = "Seconds the checks have to pass after activation.";
    };
    confirmTimeout = lib.mkOption {
      type = lib.types.ints.positive;
      default = 120;
      description = "Seconds the deployer has to reach the host again after the checks passed.";
    };
    # From the model (modules/staging.nix, promotion.nix), for the runner to read with the hive.
    # The system does not depend on it.
    model = lib.mkOption {
      type = lib.types.attrsOf lib.types.anything;
      default = { };
      internal = true;
      description = "How this guest is staged (`staging`, `module`) and promoted (`promotion`).";
    };
  };

  config.environment.etc =
    lib.mapAttrs' (
      name: c:
      lib.nameValuePair "fleetkit/checks/${name}" {
        source = pkgs.writeShellScript "fleetkit-check-${name}" ''
          exec ${pkgs.coreutils}/bin/timeout ${toString c.timeout} ${pkgs.writeShellScript name c.script}
        '';
      }
    ) cfg.checks
    // lib.optionalAttrs changed {
      "fleetkit/deploy.conf".text = ''
        ROLLBACK=${if cfg.rollback then "1" else "0"}
        CHECK_TIMEOUT=${toString cfg.checkTimeout}
        CONFIRM_TIMEOUT=${toString cfg.confirmTimeout}
      '';
    };
}
