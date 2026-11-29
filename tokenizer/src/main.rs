use std::io::{self, Read};

fn tokenize_zh(text: &str) -> Vec<String> {
    let jieba = jieba_rs::Jieba::new();
    jieba
        .cut(text, true)
        .into_iter()
        .map(|s| s.to_string())
        .collect()
}

fn tokenize_ja(text: &str) -> Vec<String> {
    let dictionary = lindera::dictionary::load_dictionary("embedded://ipadic")
        .expect("failed to load ipadic dictionary");
    let segmenter =
        lindera::segmenter::Segmenter::new(lindera::mode::Mode::Normal, dictionary, None);
    let tokenizer = lindera::tokenizer::Tokenizer::new(segmenter);
    let tokens = tokenizer.tokenize(text).expect("tokenization failed");
    tokens
        .iter()
        .map(|t| t.surface.as_ref().to_string())
        .collect()
}

fn main() {
    let args: Vec<String> = std::env::args().collect();

    let mut lang = None;
    let mut json_output = false;
    let mut stdin_input = false;

    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--lang" => {
                i += 1;
                let Some(value) = args.get(i) else {
                    eprintln!("missing value for --lang (use zh or ja)");
                    std::process::exit(1);
                };
                lang = Some(value.clone());
            }
            "--json" => {
                json_output = true;
            }
            "--stdin" => {
                stdin_input = true;
            }
            _other if !_other.starts_with('-') => {
                eprintln!("positional text is not supported; write the query to stdin");
                std::process::exit(1);
            }
            _ => {
                eprintln!("unknown option: {}", args[i]);
                std::process::exit(1);
            }
        }
        i += 1;
    }

    let lang = lang.unwrap_or_else(|| {
        eprintln!("usage: dank-lookup-tokenize --lang zh|ja [--json] --stdin");
        std::process::exit(1);
    });

    if !stdin_input {
        eprintln!("--stdin is required; positional text is not supported");
        std::process::exit(1);
    }

    const MAX_STDIN_BYTES: usize = 65_536;
    let mut buf = Vec::new();
    if let Err(err) = io::stdin()
        .take((MAX_STDIN_BYTES + 1) as u64)
        .read_to_end(&mut buf)
    {
        eprintln!("failed to read stdin: {err}");
        std::process::exit(1);
    }
    if buf.len() > MAX_STDIN_BYTES {
        eprintln!("stdin exceeds 64 KiB safety limit");
        std::process::exit(1);
    }
    let text = match String::from_utf8(buf) {
        Ok(text) => text,
        Err(_) => {
            eprintln!("stdin is not valid UTF-8");
            std::process::exit(1);
        }
    };
    let text = text.trim();

    if text.is_empty() {
        if json_output {
            println!("{{\"tokens\":[]}}");
        }
        return;
    }

    let tokens = match lang.as_str() {
        "zh" => tokenize_zh(text),
        "ja" => tokenize_ja(text),
        _ => {
            eprintln!("unsupported language: {} (use zh or ja)", lang);
            std::process::exit(1);
        }
    };

    if json_output {
        let obj = serde_json::json!({"tokens": tokens});
        println!("{}", serde_json::to_string(&obj).unwrap());
    } else {
        for token in &tokens {
            println!("{}", token);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{tokenize_ja, tokenize_zh};

    #[test]
    fn chinese_tokens_preserve_the_input_text() {
        let input = "我來到北京清華大學";
        let tokens = tokenize_zh(input);
        assert!(!tokens.is_empty());
        assert_eq!(tokens.concat(), input);
    }

    #[test]
    fn japanese_tokens_preserve_the_input_text() {
        let input = "日本語の勉強";
        let tokens = tokenize_ja(input);
        assert!(!tokens.is_empty());
        assert_eq!(tokens.concat(), input);
    }
}
