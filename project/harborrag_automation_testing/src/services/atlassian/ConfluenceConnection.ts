import { config } from '../../config/env';
import { ALLOWED_EXTENSIONS_CONFLUENCE } from './ConfluenceAttachments';

export type ConfluenceConnectionInput = {
  /** Connection name in the HarborRAG project, e.g. confluence-main. */
  name: string;
  baseUrl: string;
  email: string;
  apiToken: string;
  spaceKey: string;
  /** Labels a page must carry to be ingested (config.include_labels). Empty means no label filter. The page scope
   *  of a run is the label: the connection schema has no page_ids key (page_ids is a run filter, not a config field). */
  includeLabels?: string[];
};

/**
 * Body of a Confluence connection, with the settings of confluence-main in config/sources/connectors.yaml,
 * except max_comments: that file sets 1, but HARBORRAG-1364 precondition needs at least 3 comments, so 1000 here.
 *
 * The config keys are the fields of ConfluenceSpaceConfig (packages/harborrag-adapters/.../confluence/config.py).
 */
/**
 * Connection body that ingests only the pages carrying one label, with the site and the valid token from .env.
 * The label is the run's page scope (see docs/confluence-labels.md).
 */
export function labelledConfluenceConnectionBody(input: { name: string; spaceKey: string; label: string }) {
  const email = config.atlassian.email;
  const apiToken = config.atlassian.apiToken;
  if (!email || !apiToken) {
    throw new Error('HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN must be set in .env');
  }
  return confluenceConnectionBody({
    name: input.name,
    baseUrl: config.atlassian.confluenceUrl,
    email,
    apiToken,
    spaceKey: input.spaceKey,
    includeLabels: [input.label]
  });
}

export function confluenceConnectionBody(input: ConfluenceConnectionInput) {
  return {
    source_type: 'confluence',
    name: input.name,
    credentials: { method: 'api_token', base_url: input.baseUrl, email: input.email, api_token: input.apiToken },
    config: {
      space_key: input.spaceKey,
      content_types: ['page'],
      include_labels: input.includeLabels ?? [],
      exclude_labels: [],
      include_comments: true,
      include_attachments: true,
      max_attachment_size_bytes: 20971520,
      allowed_extensions: ALLOWED_EXTENSIONS_CONFLUENCE,
      excluded_extensions: [],
      max_comments: 1000,
      max_attachments: 1000,
      fail_on_error: false
    },
    advanced: {}
  };
}
