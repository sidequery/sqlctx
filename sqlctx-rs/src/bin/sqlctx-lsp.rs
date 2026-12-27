//! Rust-native LSP server for sqlctx SQL definitions.

use std::collections::HashMap;
use std::sync::{Arc, OnceLock};

use serde_json::Value as JsonValue;
use sqlctx::runtime::parse_sql_statement_blocks_payload;
use tokio::sync::RwLock;
use tower_lsp::jsonrpc::Result;
use tower_lsp::lsp_types::{
    ClientCapabilities, CodeAction, CodeActionKind, CodeActionOrCommand, CodeActionParams,
    CodeActionProviderCapability, CodeActionResponse, CompletionItem, CompletionItemKind,
    CompletionOptions, CompletionParams, CompletionResponse, Diagnostic, DiagnosticSeverity,
    DidChangeTextDocumentParams, DidCloseTextDocumentParams, DidOpenTextDocumentParams,
    DidSaveTextDocumentParams, DocumentChanges, DocumentFormattingParams, DocumentSymbol,
    DocumentSymbolParams, DocumentSymbolResponse, GotoDefinitionParams, GotoDefinitionResponse,
    Hover, HoverContents, HoverParams, InitializeParams, InitializeResult, InitializedParams,
    Location, MarkupContent, MarkupKind, MessageType, OneOf,
    OptionalVersionedTextDocumentIdentifier, ParameterInformation, ParameterLabel, Position, Range,
    ReferenceParams, RenameParams, ServerCapabilities, SignatureHelp, SignatureHelpOptions,
    SignatureHelpParams, SignatureInformation, SymbolKind, TextDocumentEdit, TextDocumentItem,
    TextDocumentSyncCapability, TextDocumentSyncKind, TextEdit, Url, WorkspaceEdit,
};
use tower_lsp::{Client, LanguageServer, LspService, Server};

const KEYWORDS: &[&str] = &[
    "MODEL",
    "DIMENSION",
    "METRIC",
    "RELATIONSHIP",
    "SEGMENT",
    "PARAMETER",
    "PRE_AGGREGATION",
];

fn model_properties(def_type: &str) -> &'static [(&'static str, &'static str)] {
    match def_type {
        "MODEL" => &[
            ("name", "Unique model name."),
            ("table", "Physical table for the model."),
            ("sql", "Optional model SQL."),
            ("primary_key", "Primary key column."),
            ("default_time_dimension", "Default time dimension."),
        ],
        "DIMENSION" => &[
            ("name", "Unique dimension name."),
            (
                "type",
                "Dimension type (categorical, time, number, boolean).",
            ),
            ("sql", "Dimension SQL expression."),
            ("description", "Human description."),
            ("granularity", "Time granularity for time dimensions."),
        ],
        "METRIC" => &[
            ("name", "Unique metric name."),
            ("agg", "Aggregation type."),
            ("sql", "Metric SQL expression."),
            ("type", "Metric semantic type."),
            ("description", "Human description."),
        ],
        "RELATIONSHIP" => &[
            ("name", "Target model name."),
            ("type", "Relationship type."),
            ("foreign_key", "Foreign key column."),
            ("primary_key", "Primary key column."),
            ("through", "Junction model for many_to_many."),
        ],
        "SEGMENT" => &[
            ("name", "Unique segment name."),
            ("sql", "Segment filter SQL."),
            ("description", "Human description."),
            ("public", "Visibility flag."),
        ],
        "PARAMETER" => &[
            ("name", "Unique parameter name."),
            ("type", "Parameter type."),
            ("default", "Default parameter value."),
            ("description", "Human description."),
        ],
        "PRE_AGGREGATION" => &[
            ("name", "Unique pre-aggregation name."),
            ("type", "Pre-aggregation type."),
            ("measures", "Metric references included in the rollup."),
            ("dimensions", "Dimension references included in the rollup."),
            ("time_dimension", "Time dimension for granular rollups."),
            ("granularity", "Time granularity."),
        ],
        _ => &[],
    }
}

fn keyword_doc(keyword: &str) -> Option<&'static str> {
    match keyword {
        "MODEL" => Some("Top-level model definition."),
        "DIMENSION" => Some("Dimension definition inside or alongside a model."),
        "METRIC" => Some("Metric definition."),
        "RELATIONSHIP" => Some("Relationship definition between models."),
        "SEGMENT" => Some("Reusable filter segment."),
        "PARAMETER" => Some("Runtime query parameter definition."),
        "PRE_AGGREGATION" => Some("Pre-aggregation definition for query routing."),
        _ => None,
    }
}

fn symbol_kind_for_def(def_type: &str) -> SymbolKind {
    match def_type {
        "MODEL" => SymbolKind::CLASS,
        "DIMENSION" => SymbolKind::FIELD,
        "METRIC" => SymbolKind::FUNCTION,
        "RELATIONSHIP" => SymbolKind::INTERFACE,
        "SEGMENT" => SymbolKind::BOOLEAN,
        "PARAMETER" => SymbolKind::VARIABLE,
        "PRE_AGGREGATION" => SymbolKind::STRUCT,
        _ => SymbolKind::OBJECT,
    }
}

const MAX_OPEN_DOCUMENTS: usize = 512;
const MAX_DOCUMENT_BYTES: usize = 4 * 1024 * 1024;

// LSP positions count UTF-16 code units, while Rust strings use UTF-8 bytes.
// Clamp invalid positions to the preceding character boundary (or line end).
fn utf16_column_to_byte(line: &str, column: u32) -> usize {
    let mut units = 0;
    for (offset, character) in line.char_indices() {
        let next = units + character.len_utf16() as u32;
        if next > column {
            return offset;
        }
        units = next;
    }
    line.len()
}

fn is_identifier_char(character: char) -> bool {
    character.is_alphanumeric() || character == '_'
}

fn is_valid_identifier(name: &str) -> bool {
    let mut chars = name.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    if first.is_ascii_digit() || !is_identifier_char(first) {
        return false;
    }
    chars.all(is_identifier_char) && !KEYWORDS.contains(&name.to_ascii_uppercase().as_str())
}

fn strip_cr(line: &str) -> &str {
    line.strip_suffix('\r').unwrap_or(line)
}

/// Mask single-quoted strings, double-quoted strings, `--` line comments, and `/* */` block
/// comments with spaces of identical byte length (preserving `\n`) so structural scanners never
/// misinterpret keywords or parentheses inside literals/comments.
fn mask_sql_trivia(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        let b = bytes[i];
        if b == b'\'' || b == b'"' {
            let quote = b;
            out.push(b' ');
            i += 1;
            while i < bytes.len() {
                let c = bytes[i];
                if c == quote {
                    out.push(b' ');
                    i += 1;
                    if i < bytes.len() && bytes[i] == quote {
                        out.push(b' ');
                        i += 1;
                        continue;
                    }
                    break;
                }
                out.push(if c == b'\n' { b'\n' } else { b' ' });
                i += 1;
            }
        } else if b == b'-' && i + 1 < bytes.len() && bytes[i + 1] == b'-' {
            out.push(b' ');
            out.push(b' ');
            i += 2;
            while i < bytes.len() && bytes[i] != b'\n' {
                out.push(b' ');
                i += 1;
            }
        } else if b == b'/' && i + 1 < bytes.len() && bytes[i + 1] == b'*' {
            out.push(b' ');
            out.push(b' ');
            i += 2;
            let mut depth = 1usize;
            while i < bytes.len() && depth > 0 {
                if bytes[i] == b'/' && i + 1 < bytes.len() && bytes[i + 1] == b'*' {
                    depth += 1;
                    out.push(b' ');
                    out.push(b' ');
                    i += 2;
                } else if bytes[i] == b'*' && i + 1 < bytes.len() && bytes[i + 1] == b'/' {
                    depth -= 1;
                    out.push(b' ');
                    out.push(b' ');
                    i += 2;
                } else {
                    out.push(if bytes[i] == b'\n' { b'\n' } else { b' ' });
                    i += 1;
                }
            }
        } else {
            out.push(b);
            i += 1;
        }
    }
    // Safety: we only replaced ASCII delimiters/comment/string bytes with ASCII spaces,
    // preserving every multi-byte UTF-8 sequence outside strings/comments intact.
    // Wait: multi-byte UTF-8 inside strings/comments was replaced byte-for-byte with 0x20 (valid ASCII).
    String::from_utf8(out).unwrap_or_else(|_| text.to_string())
}

fn get_completion_context(text: &str, line: u32, character: u32) -> String {
    let masked = mask_sql_trivia(text);
    let lines: Vec<&str> = masked.split('\n').collect();
    if lines.is_empty() {
        return "top_level".to_string();
    }
    let raw_lines: Vec<&str> = text.split('\n').collect();
    let requested_line = line as usize;
    let clamped_line = requested_line.min(lines.len() - 1);
    let mut paren_depth: i32 = 0;
    let mut current_def: Option<&str> = None;

    for idx in (0..=clamped_line).rev() {
        let check_line = if idx == requested_line {
            let raw_line = strip_cr(raw_lines.get(idx).copied().unwrap_or(""));
            let byte_col = utf16_column_to_byte(raw_line, character);
            let masked_line = strip_cr(lines[idx]);
            &masked_line[..byte_col.min(masked_line.len())]
        } else {
            strip_cr(lines[idx])
        };

        for ch in check_line.chars().rev() {
            if ch == ')' {
                paren_depth += 1;
            } else if ch == '(' {
                paren_depth -= 1;
            }
        }

        let full_line_upper = strip_cr(lines[idx]).to_ascii_uppercase();
        for keyword in KEYWORDS {
            if let Some(pos) = full_line_upper.find(keyword) {
                let before_ok = pos == 0
                    || !(full_line_upper.as_bytes()[pos - 1].is_ascii_alphanumeric()
                        || full_line_upper.as_bytes()[pos - 1] == b'_');
                let after = pos + keyword.len();
                let after_ok = full_line_upper[after..].trim_start().starts_with('(');
                if before_ok && after_ok {
                    if paren_depth < 0 {
                        return format!("inside_{}", keyword.to_ascii_lowercase());
                    }
                    current_def = Some(keyword);
                }
            }
        }
    }

    if paren_depth < 0 {
        if let Some(keyword) = current_def {
            return format!("inside_{}", keyword.to_ascii_lowercase());
        }
    }

    "top_level".to_string()
}

fn get_word_at_position(text: &str, line: u32, character: u32) -> Option<String> {
    let lines: Vec<&str> = text.split('\n').collect();
    let line_text = strip_cr(lines.get(line as usize)?);
    if line_text.is_empty() {
        return None;
    }
    let mut offset = utf16_column_to_byte(line_text, character);
    if offset == line_text.len() {
        offset = line_text.char_indices().next_back()?.0;
    }
    if !is_identifier_char(line_text[offset..].chars().next()?) {
        return None;
    }
    let start = line_text[..offset]
        .char_indices()
        .rev()
        .find(|(_, ch)| !is_identifier_char(*ch))
        .map_or(0, |(index, ch)| index + ch.len_utf8());
    let end = line_text[offset..]
        .char_indices()
        .find(|(_, ch)| !is_identifier_char(*ch))
        .map_or(line_text.len(), |(index, _)| offset + index);
    Some(line_text[start..end].to_owned())
}

fn diagnostics_for_text(text: &str) -> Vec<Diagnostic> {
    match parse_sql_statement_blocks_payload(text) {
        Ok(_) => Vec::new(),
        Err(e) => vec![Diagnostic {
            range: Range {
                start: Position {
                    line: 0,
                    character: 0,
                },
                end: Position {
                    line: 0,
                    character: text
                        .lines()
                        .next()
                        .unwrap_or_default()
                        .encode_utf16()
                        .count() as u32,
                },
            },
            severity: Some(DiagnosticSeverity::ERROR),
            code: None,
            code_description: None,
            source: Some("sqlctx-rs".to_string()),
            message: format!("Parse error: {e}"),
            related_information: None,
            tags: None,
            data: None,
        }],
    }
}

// A diagnostic supplied by the client may predate the current document. Only
// suggest a name for a recognized block whose current text still needs it.
fn missing_name_edit(text: &str, diagnostic: &Diagnostic) -> Option<TextEdit> {
    if diagnostic.source.as_deref() != Some("sqlctx-rs") {
        return None;
    }
    let parse_error = diagnostic.message.starts_with("Parse error:");
    if parse_error {
        if !diagnostics_for_text(text)
            .iter()
            .any(|current| current.message == diagnostic.message)
        {
            return None;
        }
    } else if !(diagnostic.message.contains("name") && diagnostic.message.contains("required")) {
        return None;
    }

    // Parser diagnostics use line zero as a placeholder. Try actual block
    // headers and only accept an edit that repairs the entire document.
    let mut start = 0;
    for (line, source) in text.split_inclusive('\n').enumerate() {
        if parse_error || line == diagnostic.range.start.line as usize {
            if let Some(edit) = name_edit_for_header(text, start, source) {
                return Some(edit);
            }
        }
        start += source.len();
    }
    None
}

fn name_edit_for_header(text: &str, start: usize, source: &str) -> Option<TextEdit> {
    let (keyword, _) = source.split_once('(')?;
    let kind = keyword.trim().to_ascii_uppercase();
    if !KEYWORDS.contains(&kind.as_str()) {
        return None;
    }
    let open = start + keyword.len();
    let end = find_matching_definition_end(text, open);
    if find_definition_name(&text[open..end], open).is_some() {
        return None;
    }
    let suffix = text[open + 1..end].trim_start();
    let separator = if suffix.is_empty() {
        ");"
    } else if suffix.starts_with(')') {
        ""
    } else {
        ", "
    };
    let new_text = format!("name {}_name{separator}", kind.to_ascii_lowercase());
    let mut repaired = text.to_owned();
    repaired.insert_str(open + 1, &new_text);
    parse_sql_statement_blocks_payload(&repaired).ok()?;
    Some(TextEdit {
        range: range_for_offsets(text, open + 1, open + 1),
        new_text,
    })
}

#[derive(Debug, Clone)]
struct DefinitionInfo {
    def_type: String,
    name: String,
    range: Range,
    selection_range: Range,
}

struct LineIndex<'a> {
    text: &'a str,
    line_starts: Vec<usize>,
}

impl<'a> LineIndex<'a> {
    fn new(text: &'a str) -> Self {
        let mut line_starts = vec![0];
        for (idx, b) in text.bytes().enumerate() {
            if b == b'\n' {
                line_starts.push(idx + 1);
            }
        }
        Self { text, line_starts }
    }

    fn position(&self, offset: usize) -> Position {
        let clamped = offset.min(self.text.len());
        let line_idx = match self.line_starts.binary_search(&clamped) {
            Ok(idx) => idx,
            Err(next) => next.saturating_sub(1),
        };
        let line_start = self.line_starts[line_idx];
        let mut col = 0u32;
        for (rel, ch) in self.text[line_start..].char_indices() {
            if line_start + rel >= clamped {
                break;
            }
            col += ch.len_utf16() as u32;
        }
        Position {
            line: line_idx as u32,
            character: col,
        }
    }

    fn range(&self, start: usize, end: usize) -> Range {
        Range {
            start: self.position(start),
            end: self.position(end),
        }
    }
}

fn offset_to_position(text: &str, offset: usize) -> Position {
    let mut line = 0u32;
    let mut character = 0u32;
    for (idx, ch) in text.char_indices() {
        if idx >= offset {
            break;
        }
        if ch == '\n' {
            line += 1;
            character = 0;
        } else {
            character += ch.len_utf16() as u32;
        }
    }
    Position { line, character }
}

fn range_for_offsets(text: &str, start: usize, end: usize) -> Range {
    Range {
        start: offset_to_position(text, start),
        end: offset_to_position(text, end),
    }
}

fn find_matching_definition_end_masked(masked: &str, open_offset: usize) -> usize {
    let mut depth = 0i32;
    for (offset, ch) in masked[open_offset..].char_indices() {
        match ch {
            '(' => depth += 1,
            ')' => {
                depth -= 1;
                if depth == 0 {
                    let after_close = open_offset + offset + ch.len_utf8();
                    let rest = &masked[after_close..];
                    let semicolon_len = rest
                        .chars()
                        .take_while(|ch| ch.is_whitespace())
                        .map(char::len_utf8)
                        .sum::<usize>()
                        + usize::from(rest.trim_start().starts_with(';'));
                    return after_close + semicolon_len;
                }
            }
            _ => {}
        }
    }
    masked.len()
}

fn find_matching_definition_end(text: &str, open_offset: usize) -> usize {
    let masked = mask_sql_trivia(text);
    find_matching_definition_end_masked(&masked, open_offset)
}

fn find_definition_name(block: &str, base_offset: usize) -> Option<(String, usize, usize)> {
    let masked = mask_sql_trivia(block);
    let masked_bytes = masked.as_bytes();
    let bytes = block.as_bytes();
    let mut idx = 0usize;
    while idx + 4 <= masked_bytes.len() {
        if !masked_bytes[idx..idx + 4].eq_ignore_ascii_case(b"name") {
            idx += 1;
            continue;
        }
        let before_ok = idx == 0
            || !(masked_bytes[idx - 1].is_ascii_alphanumeric() || masked_bytes[idx - 1] == b'_');
        let after = idx + 4;
        let after_ok = after < bytes.len() && bytes[after].is_ascii_whitespace();
        if !before_ok || !after_ok {
            idx += 1;
            continue;
        }
        let mut start = after;
        while start < bytes.len() && bytes[start].is_ascii_whitespace() {
            start += 1;
        }
        if start >= bytes.len() {
            return None;
        }

        let (name_start, name_end, name) = if bytes[start] == b'"' || bytes[start] == b'\'' {
            let quote = bytes[start];
            let name_start = start + 1;
            let mut name_end = name_start;
            while name_end < bytes.len() && bytes[name_end] != quote {
                name_end += 1;
            }
            (
                name_start,
                name_end,
                block[name_start..name_end].to_string(),
            )
        } else {
            let name_start = start;
            let mut name_end = name_start;
            for ch in block[name_start..]
                .chars()
                .take_while(|ch| is_identifier_char(*ch))
            {
                name_end += ch.len_utf8();
            }
            (
                name_start,
                name_end,
                block[name_start..name_end].to_string(),
            )
        };
        if !name.is_empty() {
            return Some((name, base_offset + name_start, base_offset + name_end));
        }
        idx += 1;
    }
    None
}

fn extract_definitions(text: &str) -> Vec<DefinitionInfo> {
    let mut definitions = Vec::new();
    let masked = mask_sql_trivia(text);
    let upper = masked.to_ascii_uppercase();
    let index = LineIndex::new(text);
    let mut cursor = 0usize;
    while cursor < masked.len() {
        let mut next_match: Option<(&str, usize)> = None;
        for keyword in KEYWORDS {
            let mut search_from = cursor;
            while let Some(relative) = upper[search_from..].find(keyword) {
                let offset = search_from + relative;
                let before_ok = offset == 0
                    || !(upper.as_bytes()[offset - 1].is_ascii_alphanumeric()
                        || upper.as_bytes()[offset - 1] == b'_');
                let after_keyword = offset + keyword.len();
                let after_ok = upper[after_keyword..].trim_start().starts_with('(');
                if before_ok && after_ok {
                    if next_match
                        .as_ref()
                        .is_none_or(|(_, current_offset)| offset < *current_offset)
                    {
                        next_match = Some((keyword, offset));
                    }
                    break;
                }
                search_from = after_keyword;
            }
        }

        let Some((keyword, start_offset)) = next_match else {
            break;
        };
        let open_offset = masked[start_offset..]
            .find('(')
            .map(|relative| start_offset + relative)
            .unwrap_or(start_offset + keyword.len());
        let end_offset = find_matching_definition_end_masked(&masked, open_offset);
        let block = &text[start_offset..end_offset.min(text.len())];
        if let Some((name, name_start, name_end)) = find_definition_name(block, start_offset) {
            definitions.push(DefinitionInfo {
                def_type: keyword.to_string(),
                name,
                range: index.range(start_offset, end_offset),
                selection_range: index.range(name_start, name_end),
            });
        }
        cursor = end_offset.max(start_offset + keyword.len());
    }
    definitions
}

// The statement payload contains decoded strings, including SQL expressions.
// Select a spelling that the same grammar decodes to exactly the original value.
fn format_property_value(keyword: &str, key: &str, value: &str) -> Option<String> {
    for candidate in [
        value.to_owned(),
        format!("'{value}'"),
        format!("\"{value}\""),
    ] {
        let source = format!("{keyword} ({key} {candidate});");
        let Ok(payload) = parse_sql_statement_blocks_payload(&source) else {
            continue;
        };
        let Ok(blocks) = serde_json::from_str::<JsonValue>(&payload) else {
            continue;
        };
        let Some(properties) = blocks[0]["properties"].as_object() else {
            continue;
        };
        if properties.len() == 1 && properties.get(key).and_then(JsonValue::as_str) == Some(value) {
            return Some(candidate);
        }
    }
    None
}

fn format_sqlctx_document(text: &str) -> Option<String> {
    let payload = parse_sql_statement_blocks_payload(text).ok()?;
    let blocks: JsonValue = serde_json::from_str(&payload).ok()?;
    let blocks = blocks.as_array()?;
    let mut formatted_blocks = Vec::new();
    for block in blocks {
        let kind = block.get("kind")?.as_str()?;
        let properties = block.get("properties")?.as_object()?;
        let keyword = kind.to_ascii_uppercase();
        let keyword = if keyword == "PRE_AGGREGATION" {
            "PRE_AGGREGATION".to_string()
        } else {
            keyword
        };
        let mut lines = Vec::new();
        for (idx, (key, value)) in properties.iter().enumerate() {
            let value_text = match value {
                JsonValue::String(value) => format_property_value(&keyword, key, value)?,
                other => other.to_string(),
            };
            let comma = if idx + 1 == properties.len() { "" } else { "," };
            lines.push(format!("    {key} {value_text}{comma}"));
        }
        formatted_blocks.push(format!("{keyword} (\n{}\n);", lines.join("\n")));
    }
    Some(format!("{}\n", formatted_blocks.join("\n\n")))
}

fn signature_help_for_context(context: &str, word: Option<&str>) -> Option<SignatureHelp> {
    let keyword = context
        .strip_prefix("inside_")
        .map(|def_type| def_type.to_ascii_uppercase())
        .or_else(|| word.map(|word| word.to_ascii_uppercase()))?;
    if !KEYWORDS.contains(&keyword.as_str()) {
        return None;
    }
    let props = model_properties(&keyword)
        .iter()
        .map(|(name, _)| format!("{name}: value"))
        .collect::<Vec<_>>();
    let label = format!("{}({})", keyword, props.join(", "));
    let parameters = props
        .iter()
        .map(|label| ParameterInformation {
            label: ParameterLabel::Simple(label.clone()),
            documentation: None,
        })
        .collect::<Vec<_>>();
    Some(SignatureHelp {
        signatures: vec![SignatureInformation {
            label,
            documentation: None,
            parameters: Some(parameters),
            active_parameter: None,
        }],
        active_signature: Some(0),
        active_parameter: Some(0),
    })
}

fn reference_locations(
    uri: &Url,
    text: &str,
    word: &str,
    include_declaration: bool,
) -> Vec<Location> {
    if word.is_empty() || KEYWORDS.contains(&word.to_ascii_uppercase().as_str()) {
        return Vec::new();
    }
    let definitions = extract_definitions(text);
    let declaration_ranges = definitions
        .iter()
        .filter(|definition| definition.name.eq_ignore_ascii_case(word))
        .map(|definition| definition.selection_range)
        .collect::<Vec<_>>();
    let lower_text = text.to_ascii_lowercase();
    let lower_word = word.to_ascii_lowercase();
    let index = LineIndex::new(text);
    let mut locations = Vec::new();
    let mut cursor = 0usize;
    while cursor <= lower_text.len() {
        let Some(relative) = lower_text[cursor..].find(&lower_word) else {
            break;
        };
        let start = cursor + relative;
        let end = start + lower_word.len();
        let before_ok = text[..start]
            .chars()
            .next_back()
            .is_none_or(|ch| !is_identifier_char(ch));
        let after_ok = text[end..]
            .chars()
            .next()
            .is_none_or(|ch| !is_identifier_char(ch));
        if before_ok && after_ok {
            let range = index.range(start, end);
            let is_declaration = declaration_ranges.contains(&range);
            if include_declaration || !is_declaration {
                locations.push(Location {
                    uri: uri.clone(),
                    range,
                });
            }
        }
        cursor = end;
    }
    locations
}

// Keep the version even when an oversized update invalidates the text. A
// later full snapshot can resume service without closing and reopening.
struct Snapshot {
    document: TextDocumentItem,
    oversized: bool,
}

impl Snapshot {
    fn new(mut document: TextDocumentItem) -> Arc<Self> {
        let oversized = document.text.len() > MAX_DOCUMENT_BYTES;
        if oversized {
            document.text = String::new();
        }
        Arc::new(Self {
            document,
            oversized,
        })
    }

    fn active(&self) -> Option<&TextDocumentItem> {
        (!self.oversized).then_some(&self.document)
    }

    fn is_current(self: &Arc<Self>, docs: &HashMap<Url, Arc<Snapshot>>) -> bool {
        docs.get(&self.document.uri)
            .is_some_and(|current| Arc::ptr_eq(current, self))
    }
}

struct Backend {
    client: Client,
    documents: RwLock<HashMap<Url, Arc<Snapshot>>>,
    publish_gate: tokio::sync::Mutex<()>,
    capabilities: OnceLock<ClientCapabilities>,
}

impl Backend {
    fn supports_versioned_diagnostics(&self) -> bool {
        self.capabilities
            .get()
            .and_then(|c| c.text_document.as_ref())
            .and_then(|t| t.publish_diagnostics.as_ref())
            .and_then(|d| d.version_support)
            .unwrap_or(false)
    }

    // Publish diagnostics without holding the documents RwLock across async I/O.
    // Version numbers can repeat after a reopen. Verify the exact snapshot
    // under the publication gate, including empty diagnostics for skipped text.
    async fn publish_snapshot(&self, snapshot: Arc<Snapshot>) {
        let diagnostics = snapshot
            .active()
            .map(|doc| diagnostics_for_text(&doc.text))
            .unwrap_or_default();
        let _gate = self.publish_gate.lock().await;
        {
            let docs = self.documents.read().await;
            if !snapshot.is_current(&docs) {
                return;
            }
        }
        let uri = &snapshot.document.uri;
        self.client
            .publish_diagnostics(
                uri.clone(),
                diagnostics,
                self.supports_versioned_diagnostics()
                    .then_some(snapshot.document.version),
            )
            .await;
        if snapshot.oversized {
            self.client
                .log_message(
                    MessageType::WARNING,
                    format!("Ignoring document {uri} exceeding {MAX_DOCUMENT_BYTES} bytes"),
                )
                .await;
        }
    }

    fn workspace_edit(&self, doc: &TextDocumentItem, edits: Vec<TextEdit>) -> WorkspaceEdit {
        let versioned = self
            .capabilities
            .get()
            .and_then(|c| c.workspace.as_ref())
            .and_then(|w| w.workspace_edit.as_ref())
            .and_then(|e| e.document_changes)
            .unwrap_or(false);
        if versioned {
            WorkspaceEdit {
                document_changes: Some(DocumentChanges::Edits(vec![TextDocumentEdit {
                    text_document: OptionalVersionedTextDocumentIdentifier::new(
                        doc.uri.clone(),
                        doc.version,
                    ),
                    edits: edits.into_iter().map(OneOf::Left).collect(),
                }])),
                ..WorkspaceEdit::default()
            }
        } else {
            WorkspaceEdit {
                changes: Some(HashMap::from([(doc.uri.clone(), edits)])),
                ..WorkspaceEdit::default()
            }
        }
    }
}

#[tower_lsp::async_trait]
impl LanguageServer for Backend {
    async fn initialize(&self, params: InitializeParams) -> Result<InitializeResult> {
        let _ = self.capabilities.set(params.capabilities);
        Ok(InitializeResult {
            server_info: None,
            capabilities: ServerCapabilities {
                text_document_sync: Some(TextDocumentSyncCapability::Kind(
                    TextDocumentSyncKind::FULL,
                )),
                completion_provider: Some(CompletionOptions::default()),
                hover_provider: Some(tower_lsp::lsp_types::HoverProviderCapability::Simple(true)),
                document_formatting_provider: Some(OneOf::Left(true)),
                document_symbol_provider: Some(OneOf::Left(true)),
                definition_provider: Some(OneOf::Left(true)),
                references_provider: Some(OneOf::Left(true)),
                rename_provider: Some(OneOf::Left(true)),
                signature_help_provider: Some(SignatureHelpOptions::default()),
                code_action_provider: Some(CodeActionProviderCapability::Simple(true)),
                ..ServerCapabilities::default()
            },
        })
    }

    async fn initialized(&self, _: InitializedParams) {
        self.client
            .log_message(MessageType::INFO, "sqlctx-rs LSP initialized")
            .await;
    }

    async fn shutdown(&self) -> Result<()> {
        Ok(())
    }

    async fn did_open(&self, params: DidOpenTextDocumentParams) {
        let snapshot = Snapshot::new(params.text_document);
        let uri = snapshot.document.uri.clone();
        let inserted = {
            let mut docs = self.documents.write().await;
            if !docs.contains_key(&uri) && docs.len() >= MAX_OPEN_DOCUMENTS {
                false
            } else {
                docs.insert(uri.clone(), snapshot.clone());
                true
            }
        };
        if !inserted {
            self.client
                .log_message(
                    MessageType::WARNING,
                    format!(
                        "Ignoring document {}: max open documents ({}) reached",
                        uri, MAX_OPEN_DOCUMENTS
                    ),
                )
                .await;
            return;
        }
        self.publish_snapshot(snapshot).await;
    }

    async fn did_change(&self, mut params: DidChangeTextDocumentParams) {
        // FULL synchronization replaces the entire document. The final
        // snapshot supersedes all earlier replacements in this notification.
        let Some(change) = params.content_changes.pop() else {
            return;
        };
        if change.range.is_some() {
            return;
        }
        let uri = params.text_document.uri;
        let version = params.text_document.version;
        let snapshot = {
            let mut docs = self.documents.write().await;
            let Some(previous) = docs.get_mut(&uri) else {
                return;
            };
            if version <= previous.document.version {
                return;
            }
            *previous = Snapshot::new(TextDocumentItem {
                uri,
                version,
                text: change.text,
                language_id: previous.document.language_id.clone(),
            });
            previous.clone()
        };
        self.publish_snapshot(snapshot).await;
    }

    async fn did_save(&self, params: DidSaveTextDocumentParams) {
        let snapshot = self
            .documents
            .read()
            .await
            .get(&params.text_document.uri)
            .cloned();
        if let Some(snapshot) = snapshot {
            self.publish_snapshot(snapshot).await;
        }
    }

    async fn did_close(&self, params: DidCloseTextDocumentParams) {
        let uri = params.text_document.uri;
        let removed = {
            let mut docs = self.documents.write().await;
            docs.remove(&uri).is_some()
        };
        if removed {
            let _gate = self.publish_gate.lock().await;
            let reopened = {
                let docs = self.documents.read().await;
                docs.contains_key(&uri)
            };
            if !reopened {
                self.client.publish_diagnostics(uri, vec![], None).await;
            }
        }
    }

    async fn completion(&self, params: CompletionParams) -> Result<Option<CompletionResponse>> {
        let docs = self.documents.read().await;
        let Some(doc) = docs
            .get(&params.text_document_position.text_document.uri)
            .and_then(|snapshot| snapshot.active())
        else {
            return Ok(Some(CompletionResponse::Array(Vec::new())));
        };
        let text = &doc.text;

        let context = get_completion_context(
            text,
            params.text_document_position.position.line,
            params.text_document_position.position.character,
        );

        let mut items = Vec::new();
        if context == "top_level" {
            for keyword in KEYWORDS {
                items.push(CompletionItem {
                    label: (*keyword).to_string(),
                    kind: Some(CompletionItemKind::KEYWORD),
                    detail: Some("sqlctx definition".to_string()),
                    insert_text: Some(format!("{keyword} (\n    name $1,\n    $0\n);")),
                    insert_text_format: Some(tower_lsp::lsp_types::InsertTextFormat::SNIPPET),
                    ..CompletionItem::default()
                });
            }
        } else if let Some(def_type) = context.strip_prefix("inside_") {
            let upper = def_type.to_ascii_uppercase();
            for (prop, description) in model_properties(&upper) {
                items.push(CompletionItem {
                    label: (*prop).to_string(),
                    kind: Some(CompletionItemKind::PROPERTY),
                    detail: Some((*description).to_string()),
                    insert_text: Some(format!("{prop} $0,")),
                    insert_text_format: Some(tower_lsp::lsp_types::InsertTextFormat::SNIPPET),
                    ..CompletionItem::default()
                });
            }
        }

        Ok(Some(CompletionResponse::Array(items)))
    }

    async fn hover(&self, params: HoverParams) -> Result<Option<Hover>> {
        let docs = self.documents.read().await;
        let Some(doc) = docs
            .get(&params.text_document_position_params.text_document.uri)
            .and_then(|snapshot| snapshot.active())
        else {
            return Ok(None);
        };
        let text = &doc.text;
        let pos = params.text_document_position_params.position;
        let Some(word) = get_word_at_position(text, pos.line, pos.character) else {
            return Ok(None);
        };

        let word_upper = word.to_ascii_uppercase();
        if let Some(doc) = keyword_doc(&word_upper) {
            return Ok(Some(Hover {
                contents: HoverContents::Markup(MarkupContent {
                    kind: MarkupKind::Markdown,
                    value: format!("**{word_upper}**\n\n{doc}"),
                }),
                range: None,
            }));
        }

        let context = get_completion_context(text, pos.line, pos.character);
        if let Some(def_type) = context.strip_prefix("inside_") {
            let upper = def_type.to_ascii_uppercase();
            for (prop, description) in model_properties(&upper) {
                if prop.eq_ignore_ascii_case(&word) {
                    return Ok(Some(Hover {
                        contents: HoverContents::Markup(MarkupContent {
                            kind: MarkupKind::Markdown,
                            value: format!("**{prop}**\n\n{description}"),
                        }),
                        range: None,
                    }));
                }
            }
        }

        Ok(None)
    }

    async fn formatting(&self, params: DocumentFormattingParams) -> Result<Option<Vec<TextEdit>>> {
        let docs = self.documents.read().await;
        let Some(doc) = docs
            .get(&params.text_document.uri)
            .and_then(|snapshot| snapshot.active())
        else {
            return Ok(None);
        };
        let text = &doc.text;
        let Some(formatted) = format_sqlctx_document(text) else {
            return Ok(None);
        };
        let end = offset_to_position(text, text.len());
        Ok(Some(vec![TextEdit {
            range: Range {
                start: Position {
                    line: 0,
                    character: 0,
                },
                end,
            },
            new_text: formatted,
        }]))
    }

    async fn document_symbol(
        &self,
        params: DocumentSymbolParams,
    ) -> Result<Option<DocumentSymbolResponse>> {
        let docs = self.documents.read().await;
        let Some(doc) = docs
            .get(&params.text_document.uri)
            .and_then(|snapshot| snapshot.active())
        else {
            return Ok(Some(DocumentSymbolResponse::Nested(Vec::new())));
        };
        let text = &doc.text;
        let symbols = extract_definitions(text)
            .into_iter()
            .map(|definition| {
                #[allow(deprecated)]
                DocumentSymbol {
                    name: definition.name,
                    detail: Some(definition.def_type.clone()),
                    kind: symbol_kind_for_def(&definition.def_type),
                    tags: None,
                    deprecated: None,
                    range: definition.range,
                    selection_range: definition.selection_range,
                    children: None,
                }
            })
            .collect::<Vec<_>>();
        Ok(Some(DocumentSymbolResponse::Nested(symbols)))
    }

    async fn signature_help(&self, params: SignatureHelpParams) -> Result<Option<SignatureHelp>> {
        let docs = self.documents.read().await;
        let Some(doc) = docs
            .get(&params.text_document_position_params.text_document.uri)
            .and_then(|snapshot| snapshot.active())
        else {
            return Ok(None);
        };
        let text = &doc.text;
        let pos = params.text_document_position_params.position;
        let context = get_completion_context(text, pos.line, pos.character);
        let word = get_word_at_position(text, pos.line, pos.character);
        Ok(signature_help_for_context(&context, word.as_deref()))
    }

    async fn goto_definition(
        &self,
        params: GotoDefinitionParams,
    ) -> Result<Option<GotoDefinitionResponse>> {
        let docs = self.documents.read().await;
        let uri = params.text_document_position_params.text_document.uri;
        let Some(doc) = docs.get(&uri).and_then(|snapshot| snapshot.active()) else {
            return Ok(None);
        };
        let text = &doc.text;
        let pos = params.text_document_position_params.position;
        let Some(word) = get_word_at_position(text, pos.line, pos.character) else {
            return Ok(None);
        };
        let Some(definition) = extract_definitions(text)
            .into_iter()
            .find(|definition| definition.name.eq_ignore_ascii_case(&word))
        else {
            return Ok(None);
        };
        Ok(Some(GotoDefinitionResponse::Scalar(Location {
            uri,
            range: definition.selection_range,
        })))
    }

    async fn references(&self, params: ReferenceParams) -> Result<Option<Vec<Location>>> {
        let docs = self.documents.read().await;
        let uri = params.text_document_position.text_document.uri;
        let Some(doc) = docs.get(&uri).and_then(|snapshot| snapshot.active()) else {
            return Ok(Some(Vec::new()));
        };
        let text = &doc.text;
        let pos = params.text_document_position.position;
        let Some(word) = get_word_at_position(text, pos.line, pos.character) else {
            return Ok(Some(Vec::new()));
        };
        Ok(Some(reference_locations(
            &uri,
            text,
            &word,
            params.context.include_declaration,
        )))
    }

    async fn rename(&self, params: RenameParams) -> Result<Option<WorkspaceEdit>> {
        if !is_valid_identifier(&params.new_name) {
            return Ok(None);
        }
        let docs = self.documents.read().await;
        let uri = params.text_document_position.text_document.uri;
        let Some(doc) = docs.get(&uri).and_then(|snapshot| snapshot.active()) else {
            return Ok(None);
        };
        let text = &doc.text;
        let pos = params.text_document_position.position;
        let Some(word) = get_word_at_position(text, pos.line, pos.character) else {
            return Ok(None);
        };
        if KEYWORDS.contains(&word.to_ascii_uppercase().as_str()) {
            return Ok(None);
        }
        let edits = reference_locations(&uri, text, &word, true)
            .into_iter()
            .map(|location| TextEdit {
                range: location.range,
                new_text: params.new_name.clone(),
            })
            .collect::<Vec<_>>();
        if edits.is_empty() {
            return Ok(None);
        }
        Ok(Some(self.workspace_edit(doc, edits)))
    }

    async fn code_action(&self, params: CodeActionParams) -> Result<Option<CodeActionResponse>> {
        let docs = self.documents.read().await;
        let uri = params.text_document.uri;
        let Some(doc) = docs.get(&uri).and_then(|snapshot| snapshot.active()) else {
            return Ok(Some(Vec::new()));
        };
        let Some((diagnostic, edit)) =
            params
                .context
                .diagnostics
                .into_iter()
                .find_map(|diagnostic| {
                    missing_name_edit(&doc.text, &diagnostic).map(|edit| (diagnostic, edit))
                })
        else {
            return Ok(Some(Vec::new()));
        };
        Ok(Some(vec![CodeActionOrCommand::CodeAction(CodeAction {
            title: "Add missing name property".to_string(),
            kind: Some(CodeActionKind::QUICKFIX),
            diagnostics: Some(vec![diagnostic]),
            edit: Some(self.workspace_edit(doc, vec![edit])),
            command: None,
            is_preferred: Some(true),
            disabled: None,
            data: None,
        })]))
    }
}

#[tokio::main]
async fn main() {
    let stdin = tokio::io::stdin();
    let stdout = tokio::io::stdout();

    let (service, socket) = LspService::new(|client| Backend {
        client,
        documents: RwLock::new(HashMap::new()),
        publish_gate: tokio::sync::Mutex::new(()),
        capabilities: OnceLock::new(),
    });

    Server::new(stdin, stdout, socket).serve(service).await;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reopened_document_rejects_late_diagnostics_for_the_same_version() {
        let uri = Url::parse("file:///orders.sql").unwrap();
        let snapshot = |text: &str| {
            Snapshot::new(TextDocumentItem {
                uri: uri.clone(),
                version: 1,
                language_id: "sqlctx".into(),
                text: text.into(),
            })
        };
        let previous = snapshot("MODEL (");
        let reopened = snapshot("MODEL (name orders, table orders);");
        let mut docs = HashMap::from([(uri.clone(), previous.clone())]);
        assert!(previous.is_current(&docs));
        docs.remove(&uri);
        docs.insert(uri.clone(), reopened.clone());
        assert!(reopened.is_current(&docs));
        assert!(!previous.is_current(&docs));
    }

    #[test]
    fn missing_name_edit_locates_the_invalid_block_after_comments() {
        for (prefix, line) in [
            ("\n", 1),
            ("-- MODEL (name example);\n\n", 2),
            ("MODEL (name orders);\r\n  -- next (model)\r\n", 2),
        ] {
            let text = format!("{prefix}  MODEL ();");
            let diagnostic = diagnostics_for_text(&text).remove(0);
            let edit = missing_name_edit(&text, &diagnostic).unwrap();
            let insertion = Position::new(line, 9);
            assert_eq!(edit.range, Range::new(insertion, insertion));
            assert_eq!(edit.new_text, "name model_name");
            let repaired = format!("{prefix}  MODEL ({});", edit.new_text);
            assert!(diagnostics_for_text(&repaired).is_empty());
            assert!(missing_name_edit(&repaired, &diagnostic).is_none());
        }
    }

    #[test]
    fn completion_context_top_level() {
        let text = "\nMODEL (\n    name orders\n);\n\n";
        assert_eq!(get_completion_context(text, 5, 0), "top_level");
    }

    #[test]
    fn completion_context_inside_model() {
        let text = "MODEL (\n    name orders,\n\n);";
        assert_eq!(get_completion_context(text, 2, 4), "inside_model");
    }

    #[test]
    fn completion_context_inside_metric() {
        let text = "MODEL (name orders);\n\nMETRIC (\n    name revenue,\n\n);";
        assert_eq!(get_completion_context(text, 4, 4), "inside_metric");
    }

    #[test]
    fn completion_context_clamps_huge_line_without_dos() {
        let text = "MODEL (name orders);";
        assert_eq!(get_completion_context(text, u32::MAX, 0), "top_level");
        assert_eq!(
            get_completion_context(text, i32::MAX as u32, 0),
            "top_level"
        );
    }

    #[test]
    fn word_at_position() {
        let text = "MODEL (\n    name orders,\n);";
        assert_eq!(get_word_at_position(text, 0, 2).as_deref(), Some("MODEL"));
        assert_eq!(get_word_at_position(text, 1, 6).as_deref(), Some("name"));
        assert_eq!(get_word_at_position(text, 1, 12).as_deref(), Some("orders"));
    }

    #[test]
    fn word_at_position_handles_crlf_end_of_line() {
        let text = "MODEL (\r\n    name orders\r\n);";
        assert_eq!(get_word_at_position(text, 1, 99).as_deref(), Some("orders"));
    }

    #[test]
    fn word_at_position_none_for_whitespace() {
        let text = "MODEL (  )";
        assert_eq!(get_word_at_position(text, 0, 8), None);
    }

    #[test]
    fn extract_definitions_ignores_comments_strings_and_underscored_prefixes() {
        let text = "-- MODEL (name fake1);\n/* DIMENSION (name fake2); */\nMODEL (name orders, description 'METRIC (name fake3) )');\nDIMENSION (name total, sql MY_METRIC(a));";
        let defs = extract_definitions(text);
        let names: Vec<(&str, &str)> = defs
            .iter()
            .map(|d| (d.def_type.as_str(), d.name.as_str()))
            .collect();
        assert_eq!(names, vec![("MODEL", "orders"), ("DIMENSION", "total")]);
    }

    #[test]
    fn rename_identifier_validation() {
        assert!(is_valid_identifier("new_name_1"));
        assert!(!is_valid_identifier(""));
        assert!(!is_valid_identifier("1bad"));
        assert!(!is_valid_identifier("bad; DROP TABLE"));
        assert!(!is_valid_identifier("MODEL"));
    }

    #[test]
    fn formatting_preserves_decoded_property_values() {
        for source in [
            "MODEL (name orders, table orders, description 'Sales, refunds');",
            "MODEL (name orders, description \"Customer's sales, refunds\");",
            "MODEL (name orders, description ''); DIMENSION (name status, sql COALESCE(status, 'new'));",
            "MODEL (name orders, description 'é😀, sales'); METRIC (name revenue, sql SUM(amount));",
        ] {
            let formatted = format_sqlctx_document(source).unwrap();
            let parse = |text| serde_json::from_str::<JsonValue>(&parse_sql_statement_blocks_payload(text).unwrap()).unwrap();
            assert_eq!(parse(source), parse(&formatted), "{formatted}");
            assert_eq!(format_sqlctx_document(&formatted).unwrap(), formatted);
        }
    }

    #[test]
    fn rename_matches_whole_identifiers() {
        let text = "MODEL (name orders); DIMENSION (name id); DIMENSION (name customer_id); DIMENSION (name id_suffix); DIMENSION (name éid);";
        let locations =
            reference_locations(&Url::parse("file:///test.sql").unwrap(), text, "id", true);
        assert_eq!(locations.len(), 1);
        assert_eq!(
            locations[0].range.start.character,
            text.find("name id").unwrap() as u32 + 5
        );
    }

    #[test]
    fn utf16_positions_round_trip_with_multibyte_text() {
        let text = "MODEL (description 'é😀', name orders);";
        for (offset, _) in text.char_indices().chain([(text.len(), '\0')]) {
            let position = offset_to_position(text, offset);
            assert_eq!(utf16_column_to_byte(text, position.character), offset);
        }
        let cursor = text.find("', name").unwrap();
        let position = offset_to_position(text, cursor);
        assert_eq!(
            get_completion_context(text, 0, position.character),
            "inside_model"
        );
        let position = offset_to_position(text, text.find("orders").unwrap());
        assert_eq!(
            get_word_at_position(text, 0, position.character).as_deref(),
            Some("orders")
        );
        let definitions = extract_definitions(text);
        assert_eq!(definitions[0].selection_range.start, position);
        assert_eq!(utf16_column_to_byte("😀", 1), 0);
        assert_eq!(utf16_column_to_byte("é", 99), 2);
    }
}
