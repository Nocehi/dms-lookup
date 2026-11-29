use std::io::Write;
use std::process::{Command, Stdio};

#[test]
fn chinese_query_is_read_from_stdin_and_not_argv() {
    let executable = env!("CARGO_BIN_EXE_dank-lookup-tokenize");
    let query = "我來到北京清華大學";
    let mut child = Command::new(executable)
        .args(["--lang", "zh", "--json", "--stdin"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .expect("spawn tokenizer");
    child
        .stdin
        .as_mut()
        .expect("tokenizer stdin")
        .write_all(query.as_bytes())
        .expect("write query");
    let output = child.wait_with_output().expect("wait for tokenizer");
    assert!(output.status.success());
    let value: serde_json::Value = serde_json::from_slice(&output.stdout).expect("JSON output");
    let joined = value["tokens"]
        .as_array()
        .expect("token array")
        .iter()
        .map(|item| item.as_str().expect("token string"))
        .collect::<String>();
    assert_eq!(joined, query);
}

#[test]
fn stdin_mode_rejects_a_positional_query() {
    let executable = env!("CARGO_BIN_EXE_dank-lookup-tokenize");
    let output = Command::new(executable)
        .args(["--lang", "zh", "--stdin", "secret"])
        .output()
        .expect("run tokenizer");
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr).contains("not supported"));
    assert!(!String::from_utf8_lossy(&output.stderr).contains("secret"));
}

#[test]
fn missing_lang_value_exits_with_code_1_without_panicking() {
    let executable = env!("CARGO_BIN_EXE_dank-lookup-tokenize");
    for args in [&["--lang"][..], &["--stdin", "--lang"][..]] {
        let output = Command::new(executable)
            .args(args)
            .output()
            .expect("run tokenizer");
        assert_eq!(output.status.code(), Some(1));
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.contains("missing value for --lang"));
        assert!(!stderr.contains("panicked"));
    }
}

#[test]
fn stdin_exceeding_64kib_exits_with_code_1_without_panicking() {
    let executable = env!("CARGO_BIN_EXE_dank-lookup-tokenize");
    let oversized = vec![b'a'; 65_537];
    let mut child = Command::new(executable)
        .args(["--lang", "zh", "--json", "--stdin"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn tokenizer");
    child
        .stdin
        .as_mut()
        .expect("tokenizer stdin")
        .write_all(&oversized)
        .expect("write oversized stdin");
    let output = child.wait_with_output().expect("wait for tokenizer");
    assert_eq!(output.status.code(), Some(1));
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("64 KiB"));
    assert!(!stderr.contains("panicked"));
}

#[test]
fn invalid_utf8_stdin_exits_with_code_1_without_panicking() {
    let executable = env!("CARGO_BIN_EXE_dank-lookup-tokenize");
    let mut child = Command::new(executable)
        .args(["--lang", "zh", "--json", "--stdin"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn tokenizer");
    child
        .stdin
        .as_mut()
        .expect("tokenizer stdin")
        .write_all(&[0xff, 0xfe])
        .expect("write invalid utf8");
    let output = child.wait_with_output().expect("wait for tokenizer");
    assert_eq!(output.status.code(), Some(1));
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("UTF-8"));
    assert!(!stderr.contains("panicked"));
}
