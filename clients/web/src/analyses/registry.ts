import { tabs as compare } from './compare';
import { tabs as dvbMap } from './dvbMap';
import { tabs as frequency } from './frequency';
import { tabs as observation } from './observation';
import { tabs as thresholds } from './thresholds';
import { tabs as webAnalyses } from './webAnalyses';
import { tabs as windowTabs } from './window';

import type { AnalysisTab } from './shared';

export const analysisTabs: readonly AnalysisTab[] = [
  ...observation,
  ...webAnalyses,
  ...compare,
  ...thresholds,
  ...windowTabs,
  ...frequency,
  ...dvbMap,
];

export function availableAnalysisTabs(features?: Record<string, unknown>): AnalysisTab[] {
  return analysisTabs.filter((tab) => features?.[tab.feature] !== false);
}
