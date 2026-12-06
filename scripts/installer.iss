; SilverPalace-Toolkit (白银之城侦探手账) Inno Setup 6 中文安装脚本
; P2-UI-04：安装目录与用户数据目录严格分离；卸载默认保留用户数据库与备份（除非用户主动勾选确认）

#ifndef MyAppVersion
  #define MyAppVersion "0.1.0"
#endif
#ifndef MySourceDir
  #define MySourceDir "..\dist\SilverPalace-Toolkit-v0.1.0-win64-portable"
#endif
#ifndef MyOutputDir
  #define MyOutputDir "..\dist"
#endif

[Setup]
AppId={{8F6D6E4E-1214-4C9A-9D5E-51A7E290F0B1}
AppName=白银之城侦探手账 (SilverPalace-Toolkit)
AppVersion={#MyAppVersion}
AppPublisher=SilverPalace-Toolkit Contributors
DefaultDirName={autopf}\SilverPalace-Toolkit
DefaultGroupName=白银之城侦探手账
DisableProgramGroupPage=yes
LicenseFile=..\LICENSE
SetupIconFile=..\assets\app_icon.ico
OutputDir={#MyOutputDir}
OutputBaseFilename=SilverPalace-Toolkit-v{#MyAppVersion}-win64-Setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式(&D)"; GroupDescription: "附加任务："; Flags: unchecked

[Files]
Source: "{#MySourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\白银之城侦探手账"; Filename: "{app}\SilverPalace-Toolkit.exe"; WorkingDir: "{app}"; IconFilename: "{app}\SilverPalace-Toolkit.exe"
Name: "{autodesktop}\白银之城侦探手账"; Filename: "{app}\SilverPalace-Toolkit.exe"; WorkingDir: "{app}"; IconFilename: "{app}\SilverPalace-Toolkit.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\SilverPalace-Toolkit.exe"; Description: "立即启动白银之城侦探手账"; Flags: nowait postinstall skipifsilent

[Code]
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  UserDataDir: String;
begin
  // 卸载默认保留用户数据库（{localappdata}\SilverPalace-Toolkit）
  // 仅当用户主动点击“是”明确确认清除数据时才执行删除
  if CurUninstallStep = usPostUninstall then
  begin
    UserDataDir := ExpandConstant('{localappdata}\SilverPalace-Toolkit');
    if DirExists(UserDataDir) then
    begin
      if (not UninstallSilent) and (SuppressibleMsgBox(
        '卸载已完成。默认已保留您的破幕记录数据库与热备份文件：' + #13#10 +
        UserDataDir + #13#10 + #13#10 +
        '是否同时永久清除上述本地用户数据？（推荐选择“否”以保留抽卡历史）',
        mbConfirmation,
        MB_YESNO or MB_DEFBUTTON2,
        IDNO
      ) = IDYES) then
      begin
        DelTree(UserDataDir, True, True, True);
      end;
    end;
  end;
end;
