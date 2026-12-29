export interface UserProfile {
  readonly id: string;
  readonly email: string;
  readonly displayName: string;
  readonly createdAt: string;
}

export interface AuthSessionSummary {
  readonly id: string;
  readonly createdAt: string;
  readonly lastSeenAt: string;
  readonly expiresAt: string;
  readonly current: boolean;
}

export interface AuthRegisterRequest {
  readonly email: string;
  readonly password: string;
  readonly displayName: string;
}

export interface AuthLoginRequest {
  readonly email: string;
  readonly password: string;
}

export interface AuthTokenResponse {
  readonly accessToken: string;
  readonly tokenType: "Bearer";
  readonly expiresAt: string;
  readonly user: UserProfile;
}

export interface AuthLogoutResponse {
  readonly revoked: boolean;
  readonly revokedCount: number;
}
