//! 待办清单的比较规则。首次读取只显示数量，不为已有的待办逐条发通知。
use serde::Deserialize;
use std::collections::HashSet;

#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct Item {
    pub id: String,
    pub title: String,
    pub text: String,
    pub path: String,
}

#[derive(Deserialize)]
pub struct List {
    pub items: Vec<Item>,
}

#[derive(Default)]
pub struct Seen(Option<HashSet<String>>);

impl Seen {
    /// 返回需要通知的新待办。处理完又再次出现的，会重新通知。
    pub fn update(&mut self, items: &[Item]) -> Vec<Item> {
        let now: HashSet<String> = items.iter().map(|i| i.id.clone()).collect();
        let before = self.0.replace(now);
        match before {
            None => vec![],
            Some(old) => items.iter().filter(|i| !old.contains(&i.id)).cloned().collect(),
        }
    }
}

/// 只允许看板内部的路径，避免打开别的地址。
pub fn board_url(base: &str, path: &str) -> String {
    let ok = path.starts_with('/') && path.chars().all(|c| c.is_ascii_alphanumeric() || "/-_".contains(c));
    format!("{base}/#{}", if ok { path } else { "/" })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn item(id: &str) -> Item {
        Item { id: id.into(), title: "t".into(), text: "x".into(), path: "/".into() }
    }

    #[test]
    fn notifies_only_new_items() {
        let mut seen = Seen::default();
        assert!(seen.update(&[item("a"), item("b")]).is_empty(), "启动时已有的不通知");
        assert!(seen.update(&[item("a"), item("b")]).is_empty());
        assert_eq!(seen.update(&[item("b"), item("c")]), vec![item("c")]);
        assert!(seen.update(&[]).is_empty());
        assert_eq!(seen.update(&[item("c")]), vec![item("c")], "再次出现时重新通知");
    }

    #[test]
    fn only_board_paths() {
        assert_eq!(board_url("http://x", "/task/MD-1"), "http://x/#/task/MD-1");
        assert_eq!(board_url("http://x", "https://evil"), "http://x/#/");
        assert_eq!(board_url("http://x", "/a?b=javascript:"), "http://x/#/");
    }
}
