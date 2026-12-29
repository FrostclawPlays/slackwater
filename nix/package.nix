{
  lib,
  python3Packages,
  qt6,
}:

let
  # nixpkgs still ships tidalapi 0.8, and Slackwater needs 0.9.
  tidalapi = python3Packages.tidalapi.overridePythonAttrs (_: {
    version = "0.9.0";
    src = python3Packages.fetchPypi {
      pname = "tidalapi";
      version = "0.9.0";
      hash = "sha256-sG75Re5HC7GAs8R0zEy7OQeWyU30dXdVRZSPQgYfTiY=";
    };
    dependencies = with python3Packages; [
      isodate
      mpegdash
      python-dateutil
      requests
    ];
    # It asks for dateutil below 3, and also works with the 4 that nixpkgs has.
    pythonRelaxDeps = [ "python-dateutil" ];
  });
in
python3Packages.buildPythonApplication {
  pname = "slackwater";
  version = builtins.head (
    builtins.match ".*__version__ = \"([0-9.]+)\".*" (builtins.readFile ../slackwater/__init__.py)
  );
  pyproject = true;

  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../LICENSE
      ../README.md
      ../data
      ../pyproject.toml
      ../slackwater
    ];
  };

  build-system = [ python3Packages.setuptools ];

  nativeBuildInputs = [ qt6.wrapQtAppsHook ];
  buildInputs = [
    qt6.qtbase
    qt6.qtsvg
    qt6.qtwayland
  ];

  dependencies = [
    python3Packages.dbus-fast
    python3Packages.keyring
    python3Packages.mpv
    python3Packages.pyside6
    tidalapi
  ];
  # nixpkgs builds python-mpv under the name "mpv".
  pythonRemoveDeps = [ "python-mpv" ];

  # One wrapper for both Python and Qt.
  dontWrapQtApps = true;
  preFixup = ''
    makeWrapperArgs+=("''${qtWrapperArgs[@]}")
  '';

  postInstall = ''
    install -Dm644 data/slackwater.desktop $out/share/applications/slackwater.desktop
    install -Dm644 data/slackwater.svg $out/share/icons/hicolor/scalable/apps/slackwater.svg
  '';

  pythonImportsCheck = [ "slackwater" ];

  meta = {
    description = "Unofficial TIDAL player for Linux with lossless FLAC";
    license = lib.licenses.gpl3Only;
    mainProgram = "slackwater";
    platforms = lib.platforms.linux;
  };
}
