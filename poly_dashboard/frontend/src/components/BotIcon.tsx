import React from 'react';
import { Activity, ChartCandlestick, CloudSun, Cpu, Layers, Radar, Scale, ShieldCheck, Trophy, Users, Zap } from 'lucide-react';

interface BotIconProps {
  icon: string;
  color: string;
  size?: 'sm' | 'md' | 'lg';
}

export const BotIcon: React.FC<BotIconProps> = ({ icon, color, size = 'md' }) => {
  const iconSize = size === 'sm' ? 15 : size === 'lg' ? 22 : 18;
  const boxSize =
    size === 'sm' ? 'h-8 w-8 rounded-lg' : size === 'lg' ? 'h-12 w-12 rounded-2xl' : 'h-10 w-10 rounded-xl';

  const IconComp =
    icon === 'users'
      ? Users
      : icon === 'cloud-sun'
        ? CloudSun
        : icon === 'candlestick'
          ? ChartCandlestick
          : icon === 'trophy'
            ? Trophy
            : icon === 'scale'
              ? Scale
              : icon === 'shield-check'
                ? ShieldCheck
                : icon === 'activity'
                  ? Activity
                  : icon === 'layers'
                    ? Layers
                    : icon === 'zap'
            ? Zap
            : icon === 'radar'
              ? Radar
              : Cpu;

  return (
    <div
      className={`${boxSize} relative flex items-center justify-center shrink-0 transition-transform duration-200`}
      style={{
        backgroundColor: `${color}1f`,
        border: `1px solid ${color}42`,
        boxShadow: `0 0 22px -4px ${color}66`,
        color,
      }}
    >
      <IconComp size={iconSize} strokeWidth={2.1} />
    </div>
  );
};
