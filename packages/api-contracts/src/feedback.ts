export const FEEDBACK_TARGET_TYPES = [
  "message",
  "citation",
  "workflow_step",
  "report"
] as const;
export type FeedbackTargetType = (typeof FEEDBACK_TARGET_TYPES)[number];

export type FeedbackRating = "up" | "down";

export interface UserFeedbackItem {
  readonly id: string;
  readonly targetType: FeedbackTargetType;
  readonly targetId: string;
  readonly rating: FeedbackRating;
  readonly issueType: string | null;
  readonly comment: string | null;
  readonly correction: string | null;
  readonly createdAt: string;
  readonly updatedAt: string;
}
