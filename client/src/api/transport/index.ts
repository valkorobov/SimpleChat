import { randomUUID } from 'expo-crypto';
import { credentials } from '../../platform/credentials';
import { connect, type Change, type TypingChannel } from './events';
import { Transport } from './http';

export { ApiError, type Session, type Login, type LoginApproval, type Registration, type RequestOptions } from './http';

export const api = new Transport(credentials, randomUUID);

export function watchEvents(
  onChange: (change?: Change) => void,
  onStatus?: (connected: boolean, presence: boolean, calls: boolean, video: boolean, rooms: boolean) => void,
  typing?: TypingChannel,
) {
  return connect(api, onChange, onStatus, true, typing);
}
