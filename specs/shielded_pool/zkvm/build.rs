fn main() {
    println!("cargo:rerun-if-changed=guest");
    println!("cargo:rerun-if-changed=../relation/src");
    println!("cargo:rerun-if-changed=../relation/Cargo.toml");
    risc0_build::embed_methods();
}
