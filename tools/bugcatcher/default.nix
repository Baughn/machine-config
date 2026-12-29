{ pkgs, ... }:

pkgs.mkCranePackage {
  pname = "bugcatcher";
  version = "0.1.0";

  src = ./.;
}
