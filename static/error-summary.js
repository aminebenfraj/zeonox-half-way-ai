function summarizeError(value) {
  const message = String(value ?? "").trim();
  if (!message) return "";

  const headline = message
    .split(/\r?\n|\bCall log:\s*/i, 1)[0]
    .replace(/^Error:\s*/i, "")
    .trim();

  if (/target page, context or browser has been closed/i.test(headline)) {
    return "Chrome or the bot’s tab closed while it was working.";
  }
  if (/^(?:Locator|ElementHandle)\.\w+:\s*Timeout\b/i.test(headline)) {
    return "A page control didn’t respond in time.";
  }
  if (/^(?:Page|Frame)\.(?:goto|waitForNavigation|waitForURL|reload):\s*Timeout\b/i.test(headline)) {
    return "The page took too long to load.";
  }
  if (!headline || /^(?:Traceback \(|(?:Locator|ElementHandle|Page|Frame)\.\w+:)/i.test(headline)) {
    return "An unexpected error occurred.";
  }

  const maxLength = 120;
  if (headline.length <= maxLength) return headline;
  const preview = headline.slice(0, maxLength - 1);
  const wordEnd = preview.lastIndexOf(" ");
  return `${wordEnd > 80 ? preview.slice(0, wordEnd) : preview}…`;
}
