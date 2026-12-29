export const MCP_TRANSPORTS = ["sse", "streamable_http"] as const;
export type McpTransport = (typeof MCP_TRANSPORTS)[number];

export interface McpDiscoveredTool {
  readonly name: string;
  readonly description: string;
  readonly inputSchema: Readonly<Record<string, unknown>>;
}

export interface McpConnectionSummary {
  readonly id: string;
  readonly name: string;
  readonly transport: McpTransport;
  readonly url: string;
  readonly headerKeys: readonly string[];
  readonly enabled: boolean;
  readonly timeoutSeconds: number;
  readonly retries: number;
  readonly lastCheckOk: boolean | null;
  readonly lastCheckError: string | null;
  readonly lastCheckAt: string | null;
  readonly discoveredTools: readonly McpDiscoveredTool[];
  readonly createdAt: string;
  readonly updatedAt: string;
}

export interface McpConnectionCheckResponse {
  readonly connection: McpConnectionSummary;
  readonly ok: boolean;
  readonly tools: readonly McpDiscoveredTool[];
  readonly error: string | null;
}
