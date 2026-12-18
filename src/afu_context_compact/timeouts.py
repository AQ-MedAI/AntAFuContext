"""Background summary timeout shared by every host integration."""

# Summarizing a long history (hundreds of thousands of tokens) can take several
# minutes. Summaries run in the background, so a long limit never delays chat.
SUMMARY_TIMEOUT_SECONDS = 600.0
