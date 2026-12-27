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

    /// 清单第 52 条
    #[test]
    fn notifies_only_new_items_and_opens_only_board_pages() {
        let item = |id: &str| Item { id: id.into(), title: "t".into(), text: "x".into(), path: "/".into() };
        let mut seen = Seen::default();
        assert!(seen.update(&[item("a"), item("b")]).is_empty(), "启动时已有的不通知");
        assert!(seen.update(&[item("a"), item("b")]).is_empty(), "没有变化不通知");
        assert_eq!(seen.update(&[item("b"), item("c")]), [item("c")]);
        assert!(seen.update(&[item("b")]).is_empty());
        assert_eq!(seen.update(&[item("b"), item("c")]), [item("c")], "处理完又出现的重新通知");

        assert_eq!(board_url("http://x", "/task/MD-1"), "http://x/#/task/MD-1");
        for bad in ["https://evil", "//evil.com", "/a?b=javascript:", "/a@evil", "task/MD-1", ""] {
            assert_eq!(board_url("http://x", bad), "http://x/#/", "{bad}");
        }
    }
}
