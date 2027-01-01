import 'package:flutter/material.dart';

/// 平板/大屏断点：达到该宽度后使用侧边导航与居中内容区。
const double kTabletBreakpoint = 840;

/// 大屏正文最大宽度，避免表单、卡片和号码网格被过度拉伸。
const double kContentMaxWidth = 820;

bool isTabletWidth(BuildContext context) =>
    MediaQuery.of(context).size.width >= kTabletBreakpoint;

/// 弹窗与安全宽度：大屏略微放宽，分屏/窄窗口下不超过可用宽度。
double responsiveDialogWidth(
  BuildContext context, {
  double preferred = 420,
  double max = 720,
}) {
  final screenWidth = MediaQuery.of(context).size.width;
  final available = screenWidth - 32;
  if (available <= 0) return preferred;
  var width = preferred;
  if (screenWidth >= kTabletBreakpoint && preferred < 480) {
    width = preferred * 1.15;
  }
  if (width > max) width = max;
  return width > available ? available : width;
}

/// 按可用宽度与最小单元宽度动态计算网格列数。
int responsiveColumns(
  double maxWidth, {
  required double minTileWidth,
  int min = 2,
  int max = 12,
}) {
  if (maxWidth <= 0) return min;
  final count = (maxWidth / minTileWidth).floor();
  if (count < min) return min;
  if (count > max) return max;
  return count;
}

/// 把正文限制在舒适宽度并居中，仅在大屏生效。
Widget responsiveContent({
  required BuildContext context,
  required Widget child,
  double maxWidth = kContentMaxWidth,
}) {
  if (!isTabletWidth(context)) return child;
  return Center(
    child: ConstrainedBox(
      constraints: BoxConstraints(maxWidth: maxWidth),
      child: child,
    ),
  );
}
