use ori_core::{Core, CoreConfig};
use std::{
    fs::File,
    io::{Read, Seek, SeekFrom},
    path::Path,
    process::Command,
};

// Read SQLite's documented four-byte user_version in a closed standalone database.
fn version(path: &Path) -> u32 {
    ori_archive::checkpoint_stopped_archive(path).unwrap();
    let mut file = File::open(path).unwrap();
    file.seek(SeekFrom::Start(60)).unwrap();
    let mut bytes = [0; 4];
    file.read_exact(&mut bytes).unwrap();
    u32::from_be_bytes(bytes)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn node_startup_preserves_existing_formats_and_cli_converts_only_a_copy() {
    let fresh_dir = tempfile::tempdir().unwrap();
    let old_dir = tempfile::tempdir().unwrap();
    let copy_dir = tempfile::tempdir().unwrap();
    let fresh = CoreConfig::replay(fresh_dir.path());
    let old = CoreConfig::live(old_dir.path());
    let converted = CoreConfig::replay(copy_dir.path());
    let (fresh_path, old_path, converted_path) = (
        fresh.database.clone(),
        old.database.clone(),
        converted.database.clone(),
    );
    let core = Core::open(fresh).await.unwrap();
    core.close().await.unwrap();
    assert_eq!(version(&fresh_path), 7);

    let cli = env!("CARGO_BIN_EXE_ori-core");
    assert!(
        Command::new(cli)
            .arg("archive-materialize")
            .arg(&fresh_path)
            .arg(&old_path)
            .status()
            .unwrap()
            .success()
    );
    let core = Core::open(old).await.unwrap();
    core.close().await.unwrap();
    assert_eq!(version(&old_path), 6);
    assert!(
        Command::new(cli)
            .arg("archive-compact")
            .arg("--stopped")
            .arg(&old_path)
            .arg(&converted_path)
            .status()
            .unwrap()
            .success()
    );
    assert_eq!(version(&old_path), 6);
    let core = Core::open(converted).await.unwrap();
    core.close().await.unwrap();
    assert_eq!(version(&converted_path), 7);
}
