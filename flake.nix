{
  description = "Slackwater, an unofficial TIDAL player for Linux";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      forAllSystems =
        f:
        nixpkgs.lib.genAttrs [ "x86_64-linux" "aarch64-linux" ] (
          system: f nixpkgs.legacyPackages.${system}
        );
    in
    {
      packages = forAllSystems (pkgs: rec {
        slackwater = pkgs.callPackage ./nix/package.nix { };
        default = slackwater;
      });

      overlays.default = final: _prev: {
        slackwater = final.callPackage ./nix/package.nix { };
      };
    };
}
