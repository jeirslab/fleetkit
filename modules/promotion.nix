# fleet.estates.<estate>.promotion: who lets a new system that passed its
# staging into production (docs/staging.md, "Promotion"). `automatic` or
# `approval`; the most specific declaration wins: the guest, then the classes
# of what it holds, then the estate, then the default here. Read by
# cli/fleetkit_cli/promote.py, only in a deployment that promotes (--promote).
{ lib, config, ... }:
let
  inherit (lib) types mkOption;
  h = import ./lib.nix { inherit lib; };
  cfg = config.fleet;
  siteOf = id: lib.head (lib.splitString "/" id);
  mode = types.enum [
    "automatic"
    "approval"
  ];
  # What a mistake is hard to undo in, or takes the way back with it. An
  # estate may name more classes; these need a person until it says otherwise.
  builtin = [
    "data"
    "network"
    "sign-in"
    "hub"
  ];

  promotionType = types.submodule {
    options = {
      default = mkOption {
        type = types.nullOr mode;
        default = null;
        description = "For every guest nothing more specific is said about. null = automatic for a guest that declares it holds none of the classes (guests.<name>.holds = [ ]), approval for every other one. An automatic guest must also declare how it is staged (staging.guests.<name>), if only as `none`; until then it needs approval.";
      };
      classes = mkOption {
        type = types.attrsOf mode;
        default = { };
        example = {
          data = "automatic";
          kiosk = "approval";
        };
        description = "Per class of guest: ${lib.concatStringsSep ", " builtin}, or a class named here. A guest of several classes needs approval when one of them does.";
      };
      guests = mkOption {
        default = { };
        description = "Per guest, by its name.";
        type = types.attrsOf (
          types.submodule {
            options = {
              mode = mkOption {
                type = types.nullOr mode;
                default = null;
                description = "For this guest, whatever its classes and the estate say.";
              };
              holds = mkOption {
                type = types.nullOr (types.listOf types.str);
                default = null;
                example = [ "data" ];
                description = "The classes this guest is of; [ ] = none, it can be made anew from its declaration. null = not said: it is treated as one that holds data.";
              };
            };
          }
        );
      };
    };
  };

  ruleOf =
    ename: gname:
    let
      p = cfg.estates.${ename}.promotion;
      g = cfg.guests.${ename}.${gname};
      own =
        p.guests.${gname} or {
          mode = null;
          holds = null;
        };
      # Not said: as one that holds data.
      holds = if own.holds == null then [ "data" ] else own.holds;
      byClass = c: {
        mode = p.classes.${c} or (if p.default != null then p.default else "approval");
        why = (if own.holds == null then "it is not declared what it holds" else "it holds ${c}") + lib.optionalString (!p.classes ? ${c}) (if p.default != null then ", and the estate's default" else ", by default");
      };
      ofClasses = map byClass holds;
      strict = lib.findFirst (r: r.mode == "approval") (lib.head ofClasses) ofClasses;
      rule =
        if own.mode != null then
          {
            inherit (own) mode;
            why = "declared for this guest";
          }
        else if holds != [ ] then
          strict
        else if p.default != null then
          {
            mode = p.default;
            why = "the estate's default";
          }
        else
          {
            mode = "automatic";
            why = "it holds nothing";
          };
      site = cfg.sites.${siteOf g.on};
    in
    # Automatic skips no step, so going without staging must be said (method = "none").
    (
      if rule.mode == "automatic" && !cfg.estates.${ename}.staging.guests ? ${gname} then
        {
          mode = "approval";
          why = "automatic, but it is not declared how it is staged";
        }
      else
        rule
    )
    // {
      # A snapshot comes first.
      data = lib.elem "data" holds;
      inherit (g) kind vmid;
      server =
        if site.providers ? proxmox then
          {
            id = g.on;
            inherit (lib.findFirst (n: n.id == g.on) null (lib.attrValues site.nodes)) address;
            user = site.providers.proxmox.ssh.username;
          }
        else
          null;
    };
in
{
  options.fleet = {
    estates = mkOption {
      type = types.attrsOf (
        types.submodule {
          options.promotion = mkOption {
            type = promotionType;
            default = { };
            description = "Who lets a new system into production: docs/staging.md.";
          };
        }
      );
    };
    report.promotion = mkOption {
      type = types.attrsOf (types.attrsOf h.jsonValue);
      readOnly = true;
      default = lib.mapAttrs (
        ename: _:
        lib.mapAttrs (gname: _: ruleOf ename gname) (
          lib.filterAttrs (_: g: g.nixos.module != null) (cfg.guests.${ename} or { })
        )
      ) cfg.estates;
      description = "Derived, read-only: per guest with a NixOS system, whether it is promoted automatically or after approval, and why.";
    };
  };

  config.assertions = lib.concatLists (
    lib.mapAttrsToList (
      ename: e:
      lib.concatLists (
        lib.mapAttrsToList (
          gname: g:
          let
            w = "fleet.estates.${ename}.promotion.guests.${gname}";
            known = lib.unique (builtin ++ lib.attrNames e.promotion.classes);
            unknown = lib.filter (c: !lib.elem c known) (if g.holds == null then [ ] else g.holds);
          in
          [
            {
              assertion = (cfg.guests.${ename} or { }) ? ${gname};
              message = "${w}: \"${gname}\" is not a guest of estate ${ename}";
            }
            {
              assertion = unknown == [ ];
              message = "${w}.holds: ${lib.concatStringsSep ", " unknown} is not a class (${lib.concatStringsSep ", " known}; name another under promotion.classes)";
            }
          ]
        ) e.promotion.guests
      )
    ) cfg.estates
  );
}
