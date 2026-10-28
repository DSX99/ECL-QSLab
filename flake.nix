{
  description = "ESL-QSL nix flake for control";

    inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";

    outputs = { self, nixpkgs }:
    let
        pkgs = import nixpkgs {
            system = "x86_64-linux";
        };
    in
    {
        devShells.x86_64-linux.default = pkgs.mkShell {
            packages = with pkgs; [
                (python3.withPackages (ps: with ps; [
                    
                    pyvisa
                    plotly
                    matplotlib
                    pyqt6
                    pyqtgraph
                    numpy                    
                ]))
            ];
        };
    };
}
