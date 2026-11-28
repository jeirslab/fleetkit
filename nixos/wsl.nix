# nixosModules.wsl: the kit's defaults for a NixOS-WSL instance (tools/wsl).
#
# A WSL instance is a development and build box on a small, sparse disk, not a
# machine whose history matters: flakes on, the store deduplicated, every old
# generation collected daily, and the store collected during a build when the
# disk runs low. Everything is a default, so the host's own module wins.
#
# It sets no NixOS-WSL option and imports nothing: the host brings NixOS-WSL
# (nixosModules.default of nix-community/NixOS-WSL) itself. tools/wsl/bootstrap.sh
# adds it to whichever configuration it builds; importing it twice is harmless.
{ lib, ... }:
{
  nix = {
    settings = {
      experimental-features = [
        "nix-command"
        "flakes"
      ];
      auto-optimise-store = lib.mkDefault true;
      # Collect garbage during a build when less than min-free is left, until
      # max-free is free again.
      min-free = lib.mkDefault (2 * 1024 * 1024 * 1024);
      max-free = lib.mkDefault (8 * 1024 * 1024 * 1024);
    };
    gc = {
      automatic = lib.mkDefault true;
      dates = lib.mkDefault "daily";
      persistent = lib.mkDefault true;
      # Every generation but the current one, of every profile.
      options = lib.mkDefault "--delete-old";
    };
  };

  # The NixOS manual is a large build input and has no use in a dev shell.
  documentation.nixos.enable = lib.mkDefault false;
}
