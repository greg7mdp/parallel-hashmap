# Development shell for parallel-hashmap.
#
# Usage:
#   nix-shell
#   cmake --list-presets
#   cmake --workflow --preset clang-cxx11-release
#
# g++ comes from mkShell's default stdenv; clang++ is added explicitly so both
# the gcc-* and clang-* presets from CMakePresets.json work.
{ pkgs ? import <nixpkgs> { } }:

pkgs.mkShell {
  packages = with pkgs; [
    cmake
    ninja
    clang
    gdb
  ];
}
