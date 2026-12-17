use std::env;
use std::fs;
use std::path::PathBuf;
use std::process::Command;

fn main() {
    println!("cargo:rerun-if-changed=assets/omnihub.ico");
    println!("cargo:rerun-if-changed=build.rs");

    let target_os = env::var("CARGO_CFG_TARGET_OS").unwrap_or_default();
    if target_os != "windows" {
        return;
    }

    let manifest_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").unwrap());
    let ico = manifest_dir.join("assets").join("omnihub.ico");
    if !ico.is_file() {
        return;
    }

    let out_dir = PathBuf::from(env::var("OUT_DIR").unwrap());
    let rc_path = out_dir.join("omnihub_res.rc");
    let res_obj = out_dir.join("omnihub_res.o");
    let ico_escaped = ico.to_string_lossy().replace('\\', "\\\\");

    let rc_content = format!(
        r#"1 ICON "{ico}"
1 VERSIONINFO
FILEVERSION 2,0,1,0
PRODUCTVERSION 2,0,1,0
FILEOS 0x40004
FILETYPE 0x1
BEGIN
  BLOCK "StringFileInfo"
  BEGIN
    BLOCK "040904B0"
    BEGIN
      VALUE "CompanyName", "OmniHub"
      VALUE "FileDescription", "OmniHub Desktop Suite (Native Rust)"
      VALUE "FileVersion", "2.0.1.0"
      VALUE "InternalName", "OmniHub"
      VALUE "OriginalFilename", "OmniHub.exe"
      VALUE "ProductName", "OmniHub Desktop"
      VALUE "ProductVersion", "2.0.1"
    END
  END
  BLOCK "VarFileInfo"
  BEGIN
    VALUE "Translation", 0x0409, 1200
  END
END
"#,
        ico = ico_escaped
    );

    if fs::write(&rc_path, rc_content).is_err() {
        return;
    }

    let windres = [
        "windres",
        "x86_64-w64-mingw32-windres",
        r"D:\Anothers\msys2\ucrt64\bin\windres.exe",
    ]
    .into_iter()
    .find(|cmd| {
        Command::new(cmd)
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
    });

    if let Some(wr) = windres {
        let ok = Command::new(wr)
            .args([
                "-i",
                &rc_path.to_string_lossy(),
                "-o",
                &res_obj.to_string_lossy(),
                "-O",
                "coff",
            ])
            .status()
            .map(|s| s.success())
            .unwrap_or(false);
        if ok && res_obj.is_file() {
            println!("cargo:rustc-link-arg-bin=omnihub={}", res_obj.display());
        }
    }
}
