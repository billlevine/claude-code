{ runCommand, coreutils, openssl }:
let
  pname = "preview-multipart";
  version = "1";
in
runCommand "${pname}-${version}" {
  inherit pname version;
  nativeBuildInputs = [ coreutils openssl ];
} ''
  mkdir -p "$out"
  printf '%s\n' '${pname}-${version}' > "$out/version"
  dd if=/dev/zero bs=1048576 count=128 status=none |
    openssl enc -aes-256-ctr -nosalt \
      -K 0000000000000000000000000000000000000000000000000000000000000000 \
      -iv 00000000000000000000000000000000 -out "$out/payload.bin"
  echo '95d22260fd622b29571598ebb72cb51562c447470e2e3d0bdfc8bc78242de4e9  '"$out/payload.bin" |
    sha256sum --check
''
