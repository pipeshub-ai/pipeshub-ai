import { apiClient } from '@/lib/api';

const BASE_URL = '/api/v1/prompt-library';

export const PROMPT_TITLE_MAX_LENGTH = 120;
export const PROMPT_CONTENT_MAX_LENGTH = 10_000;
export const PROMPT_SEARCH_MAX_LENGTH = 200;
export const PROMPT_PAGE_SIZE = 20;

export type PromptScope = 'mine' | 'org';

export interface LibraryPrompt {
  _id: string;
  orgId: string;
  createdBy: string;
  title: string;
  content: string;
  visibility: 'private' | 'org';
  createdAt: string;
  updatedAt: string;
}

export interface PromptPage {
  prompts: LibraryPrompt[];
  pagination: { page: number; limit: number; totalCount: number; totalPages: number };
}

export interface PromptInput {
  title: string;
  content: string;
}

export const PromptLibraryApi = {
  async list(scope: PromptScope, search: string, page: number, signal?: AbortSignal): Promise<PromptPage> {
    const { data } = await apiClient.get<PromptPage>(BASE_URL, {
      params: { scope, page, limit: PROMPT_PAGE_SIZE, ...(search ? { search } : {}) },
      signal,
    });
    return data;
  },

  async create(input: PromptInput): Promise<LibraryPrompt> {
    const { data } = await apiClient.post<{ prompt: LibraryPrompt }>(BASE_URL, input);
    return data.prompt;
  },

  async update(id: string, input: PromptInput): Promise<LibraryPrompt> {
    const { data } = await apiClient.patch<{ prompt: LibraryPrompt }>(`${BASE_URL}/${id}`, input);
    return data.prompt;
  },

  async remove(id: string): Promise<void> {
    await apiClient.delete(`${BASE_URL}/${id}`);
  },

  async publish(id: string): Promise<void> {
    await apiClient.post(`${BASE_URL}/${id}/publish`);
  },

  async unpublish(id: string): Promise<void> {
    await apiClient.post(`${BASE_URL}/${id}/unpublish`);
  },
};
