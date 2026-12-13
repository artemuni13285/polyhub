import React from 'react';
import { GlassTooltip } from './GlassTooltip';

interface InfoTipProps {
  text: string;
}

export const InfoTip: React.FC<InfoTipProps> = ({ text }) => <GlassTooltip text={text} />;
