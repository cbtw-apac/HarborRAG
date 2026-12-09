/**
 * The suite indexes the seeded Jira issues (see createChatProject), so the question is about that content;
 * a question about other topics would be answered with "nothing found" and no citations.
 */
export const QUESTION = 'What does Zephyr-Alpha-7731 say about the SSO token?';

/** Longest `message` the completions endpoint accepts. */
export const MAX_MESSAGE_LENGTH = 8_000;
