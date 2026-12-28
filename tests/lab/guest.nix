# What the lab's guests run: a web page that says which release it is, and a
# check of it. The releases that are wrong are wrong in ways that make no
# command fail. `release` comes from the estate's flake (tests/lab_e2e.sh).
{
  config,
  lib,
  pkgs,
  release,
  ...
}:
let
  address = config.fleet.compute.${config.networking.hostName}.internal_ip;
  net = lib.concatStringsSep "." (lib.take 3 (lib.splitString "." address));
in
{
  config = lib.mkMerge [
    {
      system.stateVersion = "25.11";
      documentation.enable = false;
      networking = {
        useDHCP = false;
        nameservers = [ "${net}.1" ];
        firewall.allowedTCPPorts = [ 80 ];
      };
      services.nginx = {
        enable = true;
        virtualHosts.default = {
          default = true;
          locations."/".return = ''200 "${release}"'';
        };
      };
      fleetkit.deploy = {
        checks.page.script = ''test "$(${pkgs.curl}/bin/curl -sf http://127.0.0.1/)" = ${release}'';
        checkTimeout = 20;
        confirmTimeout = 30;
      };
    }
    (lib.mkIf (!config.boot.isContainer) {
      boot.growPartition = true;
      networking = {
        usePredictableInterfaceNames = false;
        interfaces.eth0.ipv4.addresses = [
          {
            inherit address;
            prefixLength = 24;
          }
        ];
        defaultGateway = "${net}.1";
      };
    })
    # nginx starts and answers, with an error.
    (lib.mkIf (release == "broken") {
      services.nginx.virtualHosts.default.locations."/".return = lib.mkForce "503";
    })
    # Everything works on the host, and nobody can reach it.
    (lib.mkIf (release == "cutoff") {
      networking.firewall.extraCommands = "ip46tables -I nixos-fw 1 ! -i lo -j DROP";
    })
  ];
}
