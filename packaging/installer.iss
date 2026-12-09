[Setup]
AppId={{024D8DE0-D8D7-46BD-B09D-CB89484282B4}
AppName=桌面灵伴
AppVersion=3.8.0
AppPublisher=桌面灵伴
DefaultDirName={localappdata}\Programs\DesktopCompanion
DefaultGroupName=桌面灵伴
DisableWelcomePage=no
DisableDirPage=no
UsePreviousAppDir=yes
DirExistsWarning=no
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
OutputDir=..\artifacts
OutputBaseFilename=桌面灵伴安装程序
Compression=lzma2/ultra64
CompressionThreads=1
LZMADictionarySize=131072
LZMANumFastBytes=273
SolidCompression=yes
CloseApplications=force
RestartApplications=no
UninstallDisplayIcon={app}\DesktopCompanion.exe
SetupIconFile=..\src\shiyi_desktop_pet\resources\app.ico
VersionInfoVersion=3.8.0.0

[Languages]
Name: chinesesimplified; MessagesFile: "languages\ChineseSimplified.isl"

[Tasks]
Name: startup; Description: 开机自动启动桌面灵伴; Flags: checkedonce

[Files]
Source: ..\dist\DesktopCompanion\*; DestDir: {app}; Excludes: ".installed-manifest.json"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: ..\dist\DesktopCompanion\.installed-manifest.json; DestDir: {app}; DestName: .installed-manifest.pending; Flags: ignoreversion deleteafterinstall; AfterInstall: CommitInstalledManifest

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: {group}\桌面灵伴; Filename: {app}\DesktopCompanion.exe
Name: {autodesktop}\桌面灵伴; Filename: {app}\DesktopCompanion.exe

[Registry]
Root: HKCU; Subkey: Software\Microsoft\Windows\CurrentVersion\Run; ValueType: string; ValueName: DesktopCompanion; ValueData: """{app}\DesktopCompanion.exe"" --startup"; Tasks: startup; Flags: uninsdeletevalue; Check: ShouldWriteStartup

[Run]
Filename: {app}\DesktopCompanion.exe; Description: 立即运行桌面灵伴; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: {app}\DesktopCompanion.exe; Parameters: --quit-existing; Flags: runhidden waituntilterminated skipifdoesntexist; RunOnceId: QuitExisting

[UninstallDelete]
Type: files; Name: {app}\.installed-manifest.json
Type: filesandordirs; Name: {userappdata}\DesktopCompanion
Type: filesandordirs; Name: {localappdata}\DesktopCompanion

[Code]
var
  WasUpgrade: Boolean;

function GetFileAttributesW(FileName: String): LongWord;
  external 'GetFileAttributesW@kernel32.dll stdcall';

function MoveFileExW(ExistingFile, NewFile: String; Flags: LongWord): Integer;
  external 'MoveFileExW@kernel32.dll stdcall';

function IsReparsePoint(const Path: String): Boolean;
var
  Attributes: LongWord;
begin
  Attributes := GetFileAttributesW(Path);
  Result := (Attributes <> $FFFFFFFF) and ((Attributes and $400) <> 0);
end;

procedure CommitInstalledManifest();
begin
  { MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH }
  if MoveFileExW(
    ExpandConstant('{app}\.installed-manifest.pending'),
    ExpandConstant('{app}\.installed-manifest.json'),
    $9
  ) = 0 then
    RaiseException('无法保存程序文件清单。');
end;

function PathsOverlap(const LeftPath, RightPath: String): Boolean;
var
  LeftPrefix, RightPrefix: String;
begin
  LeftPrefix := Lowercase(AddBackslash(LeftPath));
  RightPrefix := Lowercase(AddBackslash(RightPath));
  Result := (Pos(LeftPrefix, RightPrefix) = 1) or (Pos(RightPrefix, LeftPrefix) = 1);
end;

function HasReparsePointInTree(const Directory: String): Boolean;
var
  Entry: TFindRec;
begin
  Result := IsReparsePoint(Directory);
  if Result or (not FindFirst(Directory + '\*', Entry)) then
    Exit;
  try
    repeat
      if (Entry.Name <> '.') and (Entry.Name <> '..') then
      begin
        Result := (Entry.Attributes and $400) <> 0;
        if (not Result) and ((Entry.Attributes and $10) <> 0) then
          Result := HasReparsePointInTree(Directory + '\' + Entry.Name);
        if Result then
          Exit;
      end;
    until not FindNext(Entry);
  finally
    FindClose(Entry);
  end;
end;

function InitializeSetup(): Boolean;
begin
  WasUpgrade := RegKeyExists(
    HKCU,
    'Software\Microsoft\Windows\CurrentVersion\Uninstall\{024D8DE0-D8D7-46BD-B09D-CB89484282B4}_is1'
  );
  Result := True;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ExistingExe: String;
  InstallDir, CustomStorageDir, Ancestor, ParentDir: String;
  ResultCode, Attempt: Integer;
begin
  Result := '';
  InstallDir := ExpandConstant('{app}');
  if PathsOverlap(InstallDir, ExpandConstant('{userappdata}\DesktopCompanion')) or
    PathsOverlap(InstallDir, ExpandConstant('{localappdata}\DesktopCompanion')) then
  begin
    Result := '程序安装目录不能与用户数据或更新缓存目录重叠。';
    Exit;
  end;
  CustomStorageDir := Trim(
    GetIniString(
      'settings',
      'pack_storage_dir',
      '',
      ExpandConstant('{userappdata}\DesktopCompanion\settings.ini')
    )
  );
  if (CustomStorageDir <> '') and PathsOverlap(InstallDir, CustomStorageDir) then
  begin
    Result := '程序安装目录不能与自定义灵宠资源存储目录重叠。';
    Exit;
  end;
  Ancestor := InstallDir;
  while Ancestor <> '' do
  begin
    if IsReparsePoint(Ancestor) then
    begin
      Result := '安装目录不能包含符号链接或目录联接。';
      Exit;
    end;
    ParentDir := ExtractFileDir(Ancestor);
    if ParentDir = Ancestor then
      Break;
    Ancestor := ParentDir;
  end;
  if HasReparsePointInTree(InstallDir + '\_internal') then
  begin
    Result := '程序文件目录含有符号链接或目录联接，无法安全覆盖。';
    Exit;
  end;
  if IsReparsePoint(InstallDir + '\.installed-manifest.json') or
    IsReparsePoint(InstallDir + '\.installed-manifest.pending') then
  begin
    Result := '程序文件清单不能是符号链接。';
    Exit;
  end;
  ExistingExe := ExpandConstant('{app}\DesktopCompanion.exe');
  if IsReparsePoint(ExistingExe) then
  begin
    Result := '程序文件不能是符号链接。';
    Exit;
  end;
  if FileExists(ExistingExe) then
  begin
    if (not Exec(
      ExistingExe,
      '--quit-existing',
      '',
      SW_HIDE,
      ewWaitUntilTerminated,
      ResultCode
    )) or (ResultCode <> 0) then
    begin
      Result := '无法关闭已运行的桌面灵伴，请稍后重试。';
      Exit;
    end;
    { Older executables can report success before releasing the mutex. }
    for Attempt := 1 to 80 do
    begin
      if not CheckForMutexes('Local\DesktopCompanion.Singleton.v2') then
        Exit;
      Sleep(100);
    end;
    if CheckForMutexes('Local\DesktopCompanion.Singleton.v2') then
      Result := '桌面灵伴尚未退出，请稍后重试。';
  end;
end;

function ShouldWriteStartup(): Boolean;
begin
  Result := (not WasUpgrade) and WizardIsTaskSelected('startup');
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    RegDeleteValue(
      HKCU,
      'Software\Microsoft\Windows\CurrentVersion\Run',
      'DesktopCompanion'
    );
end;
