# fleet.estates.<estate>.staging: how a new system of a guest is tried before
# production gets it (docs/staging.md). Off by default: a guest that is not
# named here has the method `none`. Extends the estate submodule declared in
# ./estates.nix; nothing of it reaches a provider or Pulumi's state.
#
# A method says what it needs; a provider says, for a guest and a target, what
# it offers or why not (`offers`, one entry per provider kind of a site). A
# method whose needs are not met is refused with that reason. Another
# hypervisor is one more entry in `offers` and one class in
# cli/fleetkit_cli/staging.py.
{ lib, config, ... }:
let
  inherit (lib) types mkOption;
  h = import ./lib.nix { inherit lib; };
  cfg = config.fleet;
  inherit (cfg.report) ids;

  methods = {
    none = [ ];
    throwaway = [
      "create"
      "address"
      "exec"
    ];
    copy = [
      "backup"
      "address"
      "exec"
    ];
    clone = [
      "thinClone"
      "address"
      "exec"
    ];
    standing = [
      "thinClone"
      "address"
      "exec"
    ];
    replica = [
      "otherServer"
      "backup"
      "address"
      "exec"
    ];
  };

  siteOf = id: lib.head (lib.splitString "/" id);
  lastSeg = s: lib.last (lib.splitString "/" s);
  byId = id: xs: lib.findFirst (x: x.id == id) null (lib.attrValues xs);
  first = xs: if xs == [ ] then null else lib.head xs;

  # offers.<provider kind> { g; view; t; }: per need, null (offered) or why not.
  offers.proxmox =
    {
      g,
      view,
      t,
    }:
    let
      lxc = g.kind == "lxc";
      disks = [ (view.disk // { path = "/"; volume = view.disk.datastore_id; }) ] ++ (view.mount_point or [ ]);
      typeOf = d: (cfg.sites.${siteOf g.on}.storage.${d.volume} or { type = "not a storage of the site"; }).type;
      # Seen in Proxmox 9.3 (volume_has_feature): a container's snapshot can be
      # cloned thin on LVM-thin; ZFS clones a template only.
      lacks =
        what: good:
        first (
          map (d: "${d.path} is on ${d.volume} (${typeOf d}), which has no ${what} of a running container (${lib.concatStringsSep ", " good} has)") (
            lib.filter (d: !lib.elem (typeOf d) good) disks
          )
        );
      snapshots = [
        "lvmthin"
        "zfspool"
      ];
      ofVm = why: if lxc then null else "it is a VM: ${why}";
    in
    {
      create = ofVm "its address and its keys are part of its own system";
      address = ofVm "its address is part of its own system, so a second one would answer for the first";
      exec = ofVm "it can be reached only over its network";
      thinClone =
        if !lxc then
          "it is a VM"
        else if t.on != g.on then
          "a thin clone stays on its server, ${g.on}, and the target is on ${t.on}"
        else
          lacks "thin clone" [ "lvmthin" ];
      backup =
        if !lxc then
          "it is a VM"
        else if lacks "snapshot" snapshots != null then
          lacks "snapshot" snapshots
        else
          first (
            map (d: "${d.path} is not in the guest's backups (backup = true), so a copy would lack it") (
              lib.filter (d: d.path != "/" && (d.backup or false) != true) disks
            )
          );
      otherServer = if t.on != g.on then null else "the target is on the guest's own server, ${g.on}";
    };

  targetType = types.submodule {
    options = {
      on = mkOption {
        type = types.str;
        description = "Node id (<site>/<node>) staged guests run on: any declared site.";
      };
      network = mkOption {
        type = types.str;
        description = "Network id (<site>/<network>) staged guests are on. It must not reach production: fleetkit refuses to go on when a staged guest can open a connection to its original.";
      };
      bridge = mkOption {
        type = types.str;
        description = "Bridge id (<site>/<bridge>) that carries the network, untagged or by a VLAN of it.";
      };
      datastore = mkOption {
        type = types.str;
        description = "Storage id of the disks of a staged guest. A thin clone keeps the original's storage.";
      };
      template = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = "Image id a throwaway guest starts from. null = the template the guest itself declares; it must be on the target's node.";
      };
      cores = mkOption {
        type = types.nullOr types.ints.positive;
        default = null;
        description = "CPU cores a staged guest gets at most, so that it cannot starve production. null = as many as the original.";
      };
      memoryMiB = mkOption {
        type = types.nullOr types.ints.positive;
        default = null;
        description = "Memory a staged guest gets. null = as much as the original.";
      };
    };
  };

  stagedType = types.submodule {
    options = {
      method = mkOption {
        type = types.enum (lib.attrNames methods);
        default = "none";
        description = "none: straight to production. throwaway: an empty guest from the declaration. copy: a full copy of the guest and its data. clone: a thin clone of a snapshot of the running guest. These three are destroyed afterwards. standing: a clone that keeps running beside production. replica: a copy that keeps running on another server. The last two get each new version in place.";
      };
      target = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = "Name of the staging target (staging.targets.<name>).";
      };
      vmid = mkOption {
        type = types.nullOr (types.ints.between 100 999999999);
        default = null;
        description = "vmid of the staged guest, which no declared guest of the target's site has.";
      };
      address = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = "IPv4 address of the staged guest on the target's network, without prefix.";
      };
      prepare = mkOption {
        type = types.lines;
        default = "";
        description = "Shell script run as root in a new staged guest while its network is still off, before the new system: mask user data, put test secrets in place, remove what must not run twice. It is in the Nix store: no secret in it.";
      };
      soak = mkOption {
        type = types.ints.unsigned;
        default = 0;
        description = "Seconds the staged guest must keep passing its checks after it passed them first.";
      };
      module = mkOption {
        type = types.nullOr types.path;
        default = null;
        description = "NixOS module added to the staged system only (test secrets, a smaller network). Then what is tried is not exactly what production gets, and the outcome says so. null = the same system, to the store path.";
      };
    };
  };

  stagingType = types.submodule {
    options = {
      targets = mkOption {
        type = types.attrsOf targetType;
        default = { };
        description = "Where staged guests may run.";
      };
      guests = mkOption {
        type = types.attrsOf stagedType;
        default = { };
        description = "How each guest is staged, by guest name.";
      };
    };
  };

  ipToInt = s: lib.foldl' (acc: o: acc * 256 + lib.toInt o) 0 (lib.splitString "." s);
  isIp = s: builtins.match "([0-9]{1,3}\\.){3}[0-9]{1,3}" s != null && lib.all (o: lib.toIntBase10 o <= 255) (lib.splitString "." s);
  inCidr =
    c: ip:
    let
      parts = lib.splitString "/" c;
      size = lib.foldl' (acc: _: acc * 2) 1 (lib.range 1 (32 - lib.toInt (lib.elemAt parts 1)));
    in
    ipToInt ip / size == ipToInt (lib.head parts) / size;

  siteGuests = site: lib.filter (g: siteOf g.on == site) (lib.concatMap lib.attrValues (lib.attrValues cfg.guests));
  # Every staged guest of the fleet, for the uniqueness checks.
  allStaged = lib.concatLists (
    lib.mapAttrsToList (
      e: x:
      lib.concatLists (
        lib.mapAttrsToList (
          n: s:
          lib.optional (s.method != "none" && s.target != null && x.staging.targets ? ${s.target}) {
            inherit e n s;
            t = x.staging.targets.${s.target};
          }
        ) x.staging.guests
      )
    ) cfg.estates
  );

  targetAssertions =
    ename: tname: t:
    let
      w = "fleet.estates.${ename}.staging.targets.${tname}";
      site = siteOf t.on;
      here = what: id: {
        assertion = siteOf id == site;
        message = "${w}.${what}: \"${id}\" is not of the target's site ${site}";
      };
      bridge = byId t.bridge (cfg.sites.${site} or { bridges = { }; }).bridges;
      store = byId t.datastore (cfg.sites.${site} or { storage = { }; }).storage;
    in
    [
      (h.refAssertion { where = "${w}.on"; kind = "node"; ids = ids.node; } t.on)
      (h.refAssertion { where = "${w}.network"; kind = "network"; ids = ids.network; } t.network)
      (h.refAssertion { where = "${w}.bridge"; kind = "bridge"; ids = ids.bridge; } t.bridge)
      (h.refAssertion { where = "${w}.datastore"; kind = "storage"; ids = ids.storage; } t.datastore)
      (here "network" t.network)
      (here "bridge" t.bridge)
      (here "datastore" t.datastore)
      {
        assertion = store == null || lib.elem "rootdir" store.content;
        message = "${w}.datastore: storage \"${t.datastore}\" does not hold content \"rootdir\"";
      }
      {
        assertion = bridge == null || bridge.network == t.network || bridge.vlans ? ${lastSeg t.network};
        message = "${w}.bridge: \"${t.bridge}\" does not carry the network \"${t.network}\"";
      }
    ]
    ++ h.optionalRefAssertions { where = "${w}.template"; kind = "image"; ids = ids.image; } t.template;

  stagedAssertions =
    ename: e: gname: s:
    let
      w = "fleet.estates.${ename}.staging.guests.${gname}";
      g = (cfg.guests.${ename} or { }).${gname} or null;
      t = if s.target == null then null else e.staging.targets.${s.target} or null;
      # A target that is wrong itself is reported by its own assertions.
      whole = t != null && lib.elem t.on ids.node && lib.elem t.network ids.network;
      kinds = lib.attrNames cfg.sites.${siteOf t.on}.providers;
      kind = first (lib.filter (k: offers ? ${k}) kinds);
      site = siteOf t.on;
      net = byId t.network cfg.sites.${site}.networks;
      needs = methods.${s.method};
      offered = offers.${kind} {
        inherit g t;
        view = cfg.report.providerView.${ename}.${gname}.args;
      };
      unmet = first (lib.filter (n: offered.${n} != null) needs);
      others = lib.filter (x: !(x.e == ename && x.n == gname) && siteOf x.t.on == site) allStaged;
      set = field: {
        assertion = s.${field} != null;
        message = "${w}.${field}: the method ${s.method} needs it";
      };
    in
    [
      {
        assertion = g != null;
        message = "${w}: \"${gname}\" is not a guest of estate ${ename}";
      }
    ]
    ++ lib.optionals (s.method != "none") (
      map set [
        "target"
        "vmid"
        "address"
      ]
      ++ [
        {
          assertion = s.target == null || t != null;
          message = "${w}.target: \"${toString s.target}\" is not a staging target of estate ${ename} (its targets: ${lib.concatStringsSep ", " (lib.attrNames e.staging.targets)})";
        }
        {
          assertion = g == null || g.nixos.module != null;
          message = "${w}: the guest names no nixos.module, so fleetkit has no system to try";
        }
      ]
      ++ lib.optionals (g != null && whole) (
        [
          {
            assertion = kind != null;
            message = "${w}.method: ${s.method} is not offered: site ${site} has no provider that can stage (${lib.concatStringsSep ", " kinds})";
          }
          {
            assertion = kind == null || unmet == null;
            message = "${w}.method: ${s.method} is not offered here: ${toString offered.${unmet}}";
          }
          {
            assertion = !lib.any (n: siteOf g.on == site && "${site}/${n.network}" == t.network) g.networkInterfaces;
            message = "${w}.target: its network ${t.network} is one the guest itself is on; a staged guest must not reach production";
          }
        ]
        ++ lib.optionals (s.vmid != null) [
          {
            assertion = !lib.any (o: o.vmid == s.vmid) (siteGuests site) && !lib.any (x: x.s.vmid == s.vmid) others;
            message = "${w}.vmid: ${toString s.vmid} is another guest's on site ${site}";
          }
        ]
        ++ lib.optionals (s.address != null) [
          {
            assertion = isIp s.address && inCidr net.cidr s.address;
            message = "${w}.address: \"${s.address}\" is not an address of ${t.network} (${net.cidr})";
          }
          {
            assertion =
              !lib.any (r: r.address == s.address) (lib.attrValues net.routers)
              && !lib.any (o: lib.any (n: n.network == lastSeg t.network && n.address == s.address) o.networkInterfaces) (siteGuests site)
              && !lib.any (x: x.s.address == s.address && x.t.network == t.network) others;
            message = "${w}.address: ${s.address} is taken on ${t.network}";
          }
        ]
      )
    );

  # What the runner reads (cli/fleetkit_cli/staging.py), with every reference resolved.
  planOf =
    ename: gname: s:
    let
      g = cfg.guests.${ename}.${gname};
      view = cfg.report.providerView.${ename}.${gname}.args;
      t = cfg.estates.${ename}.staging.targets.${s.target};
      site = cfg.sites.${siteOf t.on};
      net = byId t.network site.networks;
      bridge = byId t.bridge site.bridges;
      server = id: {
        inherit id;
        address = (byId id cfg.sites.${siteOf id}.nodes).address;
        user = cfg.sites.${siteOf id}.providers.proxmox.ssh.username;
      };
      router = byId net.gateway net.routers;
      template = byId t.template site.images;
    in
    {
      inherit (g) kind;
      inherit (s) method;
      guest = g.id;
      provider = "proxmox";
      source = {
        inherit (g) vmid;
        server = server g.on;
        addresses = lib.attrValues g.ipv4;
      };
    }
    // lib.optionalAttrs (s.method != "none") {
      inherit (s) soak prepare;
      exact = s.module == null;
      staged = {
        inherit (s) vmid;
        server = server t.on;
        name = "${gname}-staging";
        address = "${s.address}/${lib.last (lib.splitString "/" net.cidr)}";
        gateway = if net.gateway == null || router == null then null else router.address;
        bridge = lastSeg t.bridge;
        vlan = if bridge.network == t.network then null else bridge.vlans.${lastSeg t.network};
        datastore = lastSeg t.datastore;
        inherit (t) cores memoryMiB;
      };
      # What a throwaway guest is created from.
      declared = {
        template = if t.template != null then template.volumeId else view.operating_system.template_file_id or null;
        osType = view.operating_system.type or null;
        unprivileged = view.unprivileged or true;
        features = view.features or { };
        cores = view.cpu.cores or null;
        memoryMiB = view.memory.dedicated or null;
        swapMiB = view.memory.swap or null;
        rootSize = view.disk.size or null;
        mounts = map (m: { inherit (m) path; size = m.size or null; }) (view.mount_point or [ ]);
      };
    };
in
{
  options.fleet = {
    estates = mkOption {
      type = types.attrsOf (
        types.submodule {
          options.staging = mkOption {
            type = stagingType;
            default = { };
            description = "How new systems are tried before production gets them: docs/staging.md.";
          };
        }
      );
    };
    report.staging = mkOption {
      type = types.attrsOf (types.attrsOf h.jsonValue);
      readOnly = true;
      default = lib.mapAttrs (
        ename: e: lib.mapAttrs (planOf ename) e.staging.guests
      ) (lib.filterAttrs (_: e: e.staging.guests != { }) cfg.estates);
      description = "Derived, read-only: per guest that says how it is staged, what the runner needs to do it.";
    };
  };

  config.assertions = lib.concatLists (
    lib.mapAttrsToList (
      ename: e:
      lib.concatLists (lib.mapAttrsToList (targetAssertions ename) e.staging.targets)
      ++ lib.concatLists (lib.mapAttrsToList (stagedAssertions ename e) e.staging.guests)
    ) cfg.estates
  );
}
